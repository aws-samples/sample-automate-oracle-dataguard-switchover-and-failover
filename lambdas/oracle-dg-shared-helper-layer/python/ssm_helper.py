"""
Shared helper to execute commands on Oracle DB EC2 instances via SSM Run Command.
All DB-specific parameters are passed at runtime via a config dict from Step Functions input.
Only SNS_TOPIC_ARN remains as an env var (infrastructure-level).
SYS password is fetched from AWS Secrets Manager at runtime using the ARN in config.
"""
import boto3
import os
import time
import json


SNS_TOPIC_ARN = os.environ.get('SNS_TOPIC_ARN', '')
DYNAMODB_TABLE = os.environ.get('DR_ORCHESTRATION_TABLE', '')

# Cache Secrets Manager passwords per secret ARN within a single Lambda invocation
_password_cache: dict = {}


def get_boto3_clients(cfg: dict) -> tuple:
    """
    Return (ssm_source_client, ssm_target_client, ec2_source_client, ec2_target_client).
    If cross_account_role_arn is provided in cfg, assumes that role for all clients.
    Otherwise creates clients directly (same-account).
    """
    source_region = cfg.get('source_region', 'us-east-1')
    target_region = cfg.get('target_region', 'us-east-2')

    cross_account_role_arn = cfg.get('cross_account_role_arn', '')

    if cross_account_role_arn:
        sts = boto3.client('sts')
        resp = sts.assume_role(
            RoleArn=cross_account_role_arn,
            RoleSessionName='OracleDGAutomationSession',
            DurationSeconds=3600,
        )
        creds = resp['Credentials']
        kwargs = {
            'aws_access_key_id': creds['AccessKeyId'],
            'aws_secret_access_key': creds['SecretAccessKey'],
            'aws_session_token': creds['SessionToken'],
        }
        ssm_src = boto3.client('ssm', region_name=source_region, **kwargs)
        ssm_tgt = boto3.client('ssm', region_name=target_region, **kwargs)
        ec2_src = boto3.client('ec2', region_name=source_region, **kwargs)
        ec2_tgt = boto3.client('ec2', region_name=target_region, **kwargs)
    else:
        ssm_src = boto3.client('ssm', region_name=source_region)
        ssm_tgt = boto3.client('ssm', region_name=target_region)
        ec2_src = boto3.client('ec2', region_name=source_region)
        ec2_tgt = boto3.client('ec2', region_name=target_region)

    return ssm_src, ssm_tgt, ec2_src, ec2_tgt


def resolve_sys_password(secret_arn: str, region: str) -> str:
    """
    Fetch the SYS password from AWS Secrets Manager.
    Supports two secret formats:
      - Plain text secret: the entire SecretString is the password
      - JSON secret: looks for a 'password' or 'sys_password' key
    Results are cached for the lifetime of the Lambda container.
    """
    if secret_arn in _password_cache:
        return _password_cache[secret_arn]

    sm = boto3.client('secretsmanager', region_name=region)
    resp = sm.get_secret_value(SecretId=secret_arn)
    secret_string = resp['SecretString']

    # Try JSON first
    try:
        secret_json = json.loads(secret_string)
        password = secret_json.get('password') or secret_json.get('sys_password') or secret_json.get('Password')
        if not password:
            raise ValueError(
                f"Secret JSON does not contain 'password' or 'sys_password' key. "
                f"Available keys: {list(secret_json.keys())}"
            )
    except (json.JSONDecodeError, TypeError):
        # Plain text secret
        password = secret_string.strip()

    if not password:
        raise ValueError(f"Resolved empty password from secret {secret_arn}")

    _password_cache[secret_arn] = password
    return password


def resolve_instance_details(instance_id: str, region: str, ec2_client=None) -> dict:
    """Resolve hostname (Name tag) and private IP from EC2 instance ID."""
    ec2 = ec2_client or boto3.client('ec2', region_name=region)
    try:
        resp = ec2.describe_instances(InstanceIds=[instance_id])
        instance = resp['Reservations'][0]['Instances'][0]
        private_ip = instance.get('PrivateIpAddress', '')
        hostname = ''
        for tag in instance.get('Tags', []):
            if tag['Key'] == 'Name':
                hostname = tag['Value']
                break
        # Fallback to private DNS if no Name tag
        if not hostname:
            hostname = instance.get('PrivateDnsName', '')
        return {'hostname': hostname, 'ip': private_ip}
    except Exception as e:
        print(f"Warning: Could not resolve details for {instance_id}: {e}")
        return {'hostname': '', 'ip': ''}


def resolve_oracle_config_from_secret(secret_arn: str, region: str, oracle_sid: str = '') -> dict:
    """
    Fetch per-customer Oracle configuration from Secrets Manager.

    Supports two secret formats:
    1. db_servers list: matches by oracle_sid (or standby_oracle_sid), reads ora_secrets for credentials
    2. Flat JSON: reads password/sys_password directly
    """
    sm = boto3.client('secretsmanager', region_name=region)
    resp = sm.get_secret_value(SecretId=secret_arn)

    try:
        secret_json = json.loads(resp['SecretString'])
    except (json.JSONDecodeError, TypeError):
        raise ValueError(f"Oracle config secret must be JSON. Got plain text from {secret_arn}")

    # db_servers format — only extract sys_password, all other config from payload
    if 'db_servers' in secret_json:
        db_servers = secret_json['db_servers']
        db = next(
            (d for d in db_servers
             if oracle_sid in (
                 d.get('oracle_sid', ''),
                 d.get('standby_oracle_sid', ''),
                 d.get('primary_db_unique_name', ''),
                 d.get('standby_db_unique_name', ''),
             )),
            None
        )
        # If no match by SID, use first db_server entry (single-DB secret)
        if not db and len(db_servers) == 1:
            db = db_servers[0]
        if not db:
            available = [d.get('oracle_sid') for d in db_servers]
            raise ValueError(f"No db_server found matching oracle_sid='{oracle_sid}'. Available: {available}")
        ora_secrets = db.get('ora_secrets', {})
        password = ora_secrets.get('password') or ora_secrets.get('sys_password', '')
        if not password:
            raise ValueError(f"No password found in ora_secrets for oracle_sid='{oracle_sid}'")
        return {'sys_password': password}

    # Flat format
    password = (secret_json.get('password')
                or secret_json.get('sys_password')
                or secret_json.get('Password'))
    if not password:
        raise ValueError(
            f"Secret JSON does not contain 'password' or 'sys_password' key. "
            f"Available keys: {list(secret_json.keys())}"
        )
    return {
        'oracle_home':            secret_json.get('oracle_home', ''),
        'oracle_sid':             secret_json.get('oracle_sid', ''),
        'standby_oracle_sid':     secret_json.get('standby_oracle_sid', ''),
        'primary_db_unique_name': secret_json.get('primary_db_unique_name', ''),
        'standby_db_unique_name': secret_json.get('standby_db_unique_name', ''),
        'primary_server':         secret_json.get('primary_server', ''),
        'standby_server':         secret_json.get('standby_server', ''),
        'source_region':          secret_json.get('source_region', ''),
        'target_region':          secret_json.get('target_region', ''),
        'customer_name':          secret_json.get('customer_name', ''),
        'db_username':            secret_json.get('username', 'sys'),
        'sys_password':           password,
    }


def extract_config(event: dict, context=None) -> dict:
    """
    Extract runtime config from the Step Functions event.

    Expected payload:
    {
      "operation": "switchover",
      "config": {
        "customer_name": "...", "business_unit": "...",
        "primary_server": "...", "standby_server": "...",
        "source_region": "...", "target_region": "...",
        "oracle_home": "...", "oracle_sid": "...", "standby_oracle_sid": "...",
        "primary_db_unique_name": "...", "standby_db_unique_name": "...",
        "oracle_config_secret_name": "<secret-name>"
      }
    }
    The secret ARN is built from oracle_config_secret_name using Lambda context
    (account + region from context.invoked_function_arn).
    """
    cfg = event.get('config', {})

    if not cfg.get('db_name'):
        cfg['db_name'] = cfg.get('primary_db_unique_name', 'unknown')

    # Build secret ARN from name using Lambda context
    secret_name = cfg.get('oracle_config_secret_name', '')
    if not secret_name:
        raise ValueError("Missing required field: oracle_config_secret_name")

    if context and hasattr(context, 'invoked_function_arn'):
        account_id = context.invoked_function_arn.split(':')[4]
        region = context.invoked_function_arn.split(':')[3]
    else:
        account_id = os.environ.get('AWS_ACCOUNT_ID', '')
        region = os.environ.get('AWS_REGION', cfg.get('target_region', ''))

    secret_arn = f"arn:aws:secretsmanager:{region}:{account_id}:secret:{secret_name}"
    oracle_cfg = resolve_oracle_config_from_secret(secret_arn, region, oracle_sid=cfg.get('oracle_sid', ''))

    # Secret values fill in only missing keys (explicit config wins)
    for key, value in oracle_cfg.items():
        if value and not cfg.get(key):
            cfg[key] = value
    cfg['sys_password'] = oracle_cfg['sys_password']

    required = [
        'source_region', 'target_region',
        'primary_server', 'standby_server',
        'oracle_home', 'oracle_sid',
        'primary_db_unique_name', 'standby_db_unique_name',
    ]
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        raise ValueError(f"Missing required config keys: {missing}")

    # Auto-resolve hostnames and IPs from instance IDs if not provided
    _, _, ec2_src, ec2_tgt = get_boto3_clients(cfg)

    if not cfg.get('primary_hostname') or not cfg.get('primary_ip'):
        primary_details = resolve_instance_details(cfg['primary_server'], cfg['source_region'], ec2_src)
        cfg.setdefault('primary_hostname', primary_details['hostname'])
        cfg.setdefault('primary_ip', primary_details['ip'])

    if not cfg.get('standby_hostname') or not cfg.get('standby_ip'):
        standby_details = resolve_instance_details(cfg['standby_server'], cfg['target_region'], ec2_tgt)
        cfg.setdefault('standby_hostname', standby_details['hostname'])
        cfg.setdefault('standby_ip', standby_details['ip'])

    return cfg


def run_command_on_instance(instance_id: str, region: str, commands: list[str],
                            oracle_home: str, oracle_sid: str,
                            timeout_seconds: int = 120, comment: str = '',
                            ssm_client=None, cfg: dict = None) -> dict:
    """Execute shell commands on an EC2 instance via SSM Run Command."""
    if ssm_client is None:
        if cfg:
            ssm_src, ssm_tgt, _, _ = get_boto3_clients(cfg)
            ssm = ssm_tgt if region == cfg.get('target_region') else ssm_src
        else:
            ssm = boto3.client('ssm', region_name=region)
    else:
        ssm = ssm_client

    oracle_env = [
        f'export ORACLE_HOME={oracle_home}',
        f'export ORACLE_SID={oracle_sid}',
        f'export PATH=$ORACLE_HOME/bin:$PATH',
        'export NLS_DATE_FORMAT="DD-MON-YY HH24:MI:SS"',
    ]
    full_commands = oracle_env + commands

    response = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName='AWS-RunShellScript',
        Parameters={'commands': full_commands, 'executionTimeout': [str(timeout_seconds)]},
        TimeoutSeconds=timeout_seconds + 30,
        Comment=comment[:100] if comment else 'DataGuard automation',
    )

    command_id = response['Command']['CommandId']

    for _ in range(timeout_seconds // 5 + 12):
        time.sleep(5)
        result = ssm.get_command_invocation(
            CommandId=command_id,
            InstanceId=instance_id,
        )
        if result['Status'] in ('Success', 'Failed', 'TimedOut', 'Cancelled'):
            return {
                'status': result['Status'],
                'stdout': result.get('StandardOutputContent', ''),
                'stderr': result.get('StandardErrorContent', ''),
            }

    return {'status': 'TimedOut', 'stdout': '', 'stderr': 'Polling timed out'}


def run_sqlplus(cfg: dict, instance_id: str, region: str, sql: str, comment: str = '') -> dict:
    """Run a SQL*Plus command as sysdba via a base64-encoded temp script as oracle user."""
    oracle_home = cfg['oracle_home']
    oracle_sid = get_sid_for_instance(cfg, instance_id)
    ssm_src, ssm_tgt, _, _ = get_boto3_clients(cfg)
    ssm_client = ssm_tgt if region == cfg.get('target_region') else ssm_src
    import base64, random, string
    tmpname = '/tmp/ora_sql_' + ''.join(random.choices(string.ascii_lowercase, k=8)) + '.sh'
    script = (
        f"#!/bin/bash\n"
        f"export ORACLE_HOME={oracle_home}\n"
        f"export ORACLE_SID={oracle_sid}\n"
        f"export PATH=$ORACLE_HOME/bin:$PATH\n"
        f'export NLS_DATE_FORMAT="DD-MON-YY HH24:MI:SS"\n'
        f"sqlplus -s / as sysdba <<'EOF'\n"
        f"SET LINESIZE 200\n"
        f"SET PAGESIZE 50\n"
        f"SET FEEDBACK ON\n"
        f"{sql}\n"
        f"exit\n"
        f"EOF\n"
    )
    encoded = base64.b64encode(script.encode()).decode()
    cmd = (
        f"echo '{encoded}' | base64 -d > {tmpname} && "
        f"chmod 755 {tmpname} && "
        f"sudo su - oracle -c 'bash {tmpname}' ; "
        f"rm -f {tmpname}"
    )
    return run_command_on_instance(
        instance_id, region, [cmd],
        oracle_home=oracle_home, oracle_sid=oracle_sid,
        comment=comment, ssm_client=ssm_client,
    )


def run_dgmgrl(cfg: dict, instance_id: str, region: str, dgmgrl_cmd: str,
               connect_db: str = '', comment: str = '', timeout_seconds: int = 180,
               use_password: bool = False) -> dict:
    """Run a DGMGRL command via a base64-encoded temp script as oracle user."""
    db = connect_db or cfg['primary_db_unique_name']
    oracle_home = cfg['oracle_home']
    oracle_sid = get_sid_for_instance(cfg, instance_id)
    ssm_src, ssm_tgt, _, _ = get_boto3_clients(cfg)
    ssm_client = ssm_tgt if region == cfg.get('target_region') else ssm_src
    import base64, random, string

    def _build_cmd(connect_str):
        tmpname = '/tmp/ora_dg_' + ''.join(random.choices(string.ascii_lowercase, k=8)) + '.sh'
        script = (
            f"#!/bin/bash\n"
            f"export ORACLE_HOME={oracle_home}\n"
            f"export ORACLE_SID={oracle_sid}\n"
            f"export PATH=$ORACLE_HOME/bin:$PATH\n"
            f"dgmgrl {connect_str} <<'EOF'\n"
            f"{dgmgrl_cmd}\n"
            f"exit\n"
            f"EOF\n"
        )
        encoded = base64.b64encode(script.encode()).decode()
        return (
            f"echo '{encoded}' | base64 -d > {tmpname} && "
            f"chmod 755 {tmpname} && "
            f"sudo su - oracle -c 'bash {tmpname}' ; "
            f"rm -f {tmpname}"
        )

    pw_connect = f"\"sys/{cfg.get('sys_password', '')}@{db}\""

    if use_password:
        result = run_command_on_instance(
            instance_id, region, [_build_cmd(pw_connect)],
            oracle_home=oracle_home, oracle_sid=oracle_sid,
            timeout_seconds=timeout_seconds, comment=comment, ssm_client=ssm_client,
        )
    else:
        # Try OS auth first
        result = run_command_on_instance(
            instance_id, region, [_build_cmd("/")],
            oracle_home=oracle_home, oracle_sid=oracle_sid,
            timeout_seconds=timeout_seconds, comment=comment, ssm_client=ssm_client,
        )
        # If OS auth failed, retry with password
        if result['status'] != 'Success' or 'ORA-01017' in result.get('stdout', ''):
            result = run_command_on_instance(
                instance_id, region, [_build_cmd(pw_connect)],
                oracle_home=oracle_home, oracle_sid=oracle_sid,
                timeout_seconds=timeout_seconds, comment=comment + ' (fallback)',
                ssm_client=ssm_client,
            )
    return result


def get_sid_for_instance(cfg: dict, instance_id: str) -> str:
    """Return the correct ORACLE_SID based on whether this is the primary or standby instance."""
    if instance_id == cfg['standby_server']:
        return cfg.get('standby_oracle_sid', cfg['oracle_sid'])
    return cfg['oracle_sid']


def publish_sns(subject: str, message: str):
    """Publish a notification to the configured SNS topic."""
    sns = boto3.client('sns', region_name=os.environ.get('AWS_REGION', 'us-east-2'))
    sns.publish(
        TopicArn=SNS_TOPIC_ARN,
        Subject=subject[:100],
        Message=message,
    )


def put_dr_orchestration_entry(cfg: dict, operation: str, status: str, details: dict = None):
    """
    Write per-DB-server entries to DynamoDB (one per server).
    PK: db_server_name (hostname)
    SK: customer
    """
    from datetime import datetime, timezone
    dynamodb = boto3.resource('dynamodb', region_name=os.environ.get('AWS_REGION', 'us-east-2'))
    table = dynamodb.Table(DYNAMODB_TABLE)
    timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    customer = cfg.get('customer_name', 'unknown')
    bu = cfg.get('business_unit', 'lab')
    src_region = cfg.get('source_region', '')
    tgt_region = cfg.get('target_region', '')
    primary_host = cfg.get('primary_hostname') or cfg.get('primary_server', 'unknown')
    standby_host = cfg.get('standby_hostname') or cfg.get('standby_server', 'unknown')

    if operation == 'switchover':
        fo_status = status.lower()
        fb_status = status.lower()
    elif operation == 'failover':
        fo_status = status.lower()
        fb_status = 'pending'
    else:
        fo_status = status.lower()
        fb_status = status.lower()

    # Entry for old primary (now standby) — regions as original
    item1 = {
        'db_server_name': primary_host,
        'customer': customer, 'business_unit': bu, 'database_type': 'oracle',
        'source_region': src_region, 'target_region': tgt_region,
        'failover_status': fo_status, 'failback_status': fb_status,
        'timestamp': timestamp,
    }
    # Entry for old standby (now primary) — regions swapped
    item2 = {
        'db_server_name': standby_host,
        'customer': customer, 'business_unit': bu, 'database_type': 'oracle',
        'source_region': tgt_region, 'target_region': src_region,
        'failover_status': fo_status, 'failback_status': fb_status,
        'timestamp': timestamp,
    }

    table.put_item(Item=item1)
    table.put_item(Item=item2)
    print(f"DynamoDB entries: {operation} | {status} | servers={primary_host},{standby_host} | customer={customer} | {timestamp}")
    return [item1, item2]
