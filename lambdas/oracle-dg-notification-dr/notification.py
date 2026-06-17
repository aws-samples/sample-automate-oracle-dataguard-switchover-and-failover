"""
Notification Lambda - Sends formatted SNS notifications for all
Data Guard automation events: pre-checks, switchover, failover.
Resolves EC2 hostnames and IPs automatically.
"""
import json
import boto3
from ssm_helper import publish_sns

SEP = '=' * 60


def _resolve_instance_details(instance_id, region):
    """Resolve OS hostname (via SSM), Name tag, private IP from EC2 instance ID."""
    ec2 = boto3.client('ec2', region_name=region)
    try:
        resp = ec2.describe_instances(InstanceIds=[instance_id])
        instance = resp['Reservations'][0]['Instances'][0]
        private_ip = instance.get('PrivateIpAddress', '')
        private_dns = instance.get('PrivateDnsName', '')
        name_tag = ''
        for tag in instance.get('Tags', []):
            if tag['Key'] == 'Name':
                name_tag = tag['Value']
                break

        os_hostname = ''
        try:
            ssm = boto3.client('ssm', region_name=region)
            info = ssm.describe_instance_information(
                Filters=[{'Key': 'InstanceIds', 'Values': [instance_id]}]
            )
            if info.get('InstanceInformationList'):
                os_hostname = info['InstanceInformationList'][0].get('ComputerName', '')
                print(f"SSM ComputerName for {instance_id}: {os_hostname}")
        except Exception as e:
            print(f"SSM inventory lookup failed for {instance_id}: {e}")

        hostname = os_hostname or name_tag or private_dns
        return {'hostname': hostname, 'ip': private_ip}
    except Exception as e:
        print(f"Warning: Could not resolve details for {instance_id}: {e}")
        return {'hostname': '', 'ip': ''}


def _enrich_config(cfg):
    """Resolve hostnames and IPs from EC2 instance IDs if not already populated."""
    for role, server_key, region_key in [
        ('primary', 'primary_server', 'source_region'),
        ('standby', 'standby_server', 'target_region'),
    ]:
        if cfg.get(server_key) and not cfg.get(f'{role}_hostname'):
            try:
                details = _resolve_instance_details(cfg[server_key], cfg.get(region_key, ''))
                cfg[f'{role}_hostname'] = details.get('hostname', '')
                cfg[f'{role}_ip'] = details.get('ip', '')
                if not cfg[f'{role}_hostname']:
                    print(f"Warning: Resolved empty hostname for {role} ({cfg[server_key]}). "
                          f"Check EC2 Name tag and SSM agent registration.")
            except Exception as e:
                print(f"Warning: Could not resolve {role} hostname for {cfg[server_key]}: {e}")
                cfg.setdefault(f'{role}_hostname', '')
                cfg.setdefault(f'{role}_ip', '')
        elif cfg.get(f'{role}_hostname'):
            print(f"Using pre-resolved {role} hostname: {cfg[f'{role}_hostname']}")
    return cfg


# ── Section Builders ──────────────────────────────────────────

def _section(title, rows):
    """Build a boxed section with title and key-value rows."""
    lines = [SEP, f'  {title}', SEP]
    for row in rows:
        lines.append(f'  {row}')
    lines.append(SEP)
    return '\n'.join(lines)


def _server_info(cfg, show_role_change=False):
    """Server details section."""
    rows = []
    if cfg.get('customer_name'):
        rows.append(f"Customer:      {cfg['customer_name']}")

    if show_role_change:
        # After switchover/failover: show old → new roles clearly
        rows.append(f"")
        rows.append(f"  OLD Primary (now Standby):")
        rows.append(f"    Instance:  {cfg.get('primary_server', '?')}")
        rows.append(f"    Hostname:  {cfg.get('primary_hostname') or 'N/A'}")
        rows.append(f"    IP:        {cfg.get('primary_ip') or 'N/A'}")
        rows.append(f"    DB Name:   {cfg.get('primary_db_unique_name', '?')}")
        rows.append(f"")
        rows.append(f"  NEW Primary (was Standby):")
        rows.append(f"    Instance:  {cfg.get('standby_server', '?')}")
        rows.append(f"    Hostname:  {cfg.get('standby_hostname') or 'N/A'}")
        rows.append(f"    IP:        {cfg.get('standby_ip') or 'N/A'}")
        rows.append(f"    DB Name:   {cfg.get('standby_db_unique_name', '?')}")
    else:
        rows.append(f"Primary:       {cfg.get('primary_server', '?')}")
        rows.append(f"  Hostname:    {cfg.get('primary_hostname') or 'N/A'}")
        rows.append(f"  IP:          {cfg.get('primary_ip') or 'N/A'}")
        rows.append(f"Standby:       {cfg.get('standby_server', '?')}")
        rows.append(f"  Hostname:    {cfg.get('standby_hostname') or 'N/A'}")
        rows.append(f"  IP:          {cfg.get('standby_ip') or 'N/A'}")

    rows.append(f"Regions:       {cfg.get('source_region', '?')} -> {cfg.get('target_region', '?')}")
    if not show_role_change:
        rows.append(f"Primary DB:    {cfg.get('primary_db_unique_name', '?')}")
        rows.append(f"Standby DB:    {cfg.get('standby_db_unique_name', '?')}")
    return _section('SERVER DETAILS', rows)


def _rpo_section(scn_data):
    """RPO / Data Loss Assessment section."""
    if not scn_data:
        return ''
    rows = [
        f"Pre-Failover SCN (last applied):   {scn_data.get('current_scn', 'N/A')}",
        f"Post-Failover SCN (new primary):   {scn_data.get('post_failover_scn', 'N/A')}",
        f"SCN Delta:                         {scn_data.get('scn_delta', 'N/A')}",
        f"Last Applied Time:                 {scn_data.get('last_applied_time', 'N/A')}",
        f"Post-Failover Time:                {scn_data.get('post_failover_time', 'N/A')}",
        f"",
        f"Archivelog Gap (recv - applied):    {scn_data.get('archivelog_gap', 'N/A')} sequences",
        f"Last Applied Seq:                  {scn_data.get('last_applied_seq', 'N/A')}",
        f"Last Received Seq:                 {scn_data.get('last_received_seq', 'N/A')}",
        f"Last Received Time:                {scn_data.get('last_received_time', 'N/A')}",
        f"",
        f"Transport Lag (DG Broker):         {scn_data.get('transport_lag', 'N/A')}",
        f"Apply Lag (DG Broker):             {scn_data.get('apply_lag', 'N/A')}",
        f"Estimated Data Loss (DG Broker):   {scn_data.get('estimated_data_loss', 'N/A')}",
    ]
    return '\n' + _section('RPO / DATA LOSS ASSESSMENT', rows)


def _rto_section(scn_data):
    """RTO / Recovery Time section."""
    if not scn_data or not scn_data.get('rto_total_duration_sec'):
        return ''
    rows = [
        f"Start Time:            {scn_data.get('rto_start_time', 'N/A')}",
        f"End Time:              {scn_data.get('rto_end_time', 'N/A')}",
        f"Pre-checks Duration:   {scn_data.get('rto_precheck_duration_sec', 'N/A')} seconds",
        f"Failover Duration:     {scn_data.get('rto_failover_duration_sec', 'N/A')} seconds",
        f"Total RTO:             {scn_data.get('rto_total_duration_sec', 'N/A')} seconds",
    ]
    return '\n' + _section('RTO / RECOVERY TIME', rows)


def _clean_oracle_output(raw):
    """Strip Oracle noise from command output, keep only meaningful lines."""
    if not raw:
        return []
    skip_patterns = [
        'Last login:', 'DGMGRL for Linux:', 'Version ', 'Copyright (c)',
        'Welcome to DGMGRL', 'Connected to', 'Connected as', 'DGMGRL>',
        '---', 'rows selected', 'row selected', 'no rows selected',
        'PL/SQL procedure', 'Session altered', 'Elapsed:',
    ]
    lines = []
    for line in str(raw).split('\n'):
        stripped = line.strip()
        if not stripped:
            continue
        if any(p in stripped for p in skip_patterns):
            continue
        # Skip lines that are just dashes or equals
        if all(c in '-= ' for c in stripped):
            continue
        lines.append(stripped)
    return lines


def _format_check_name(name):
    """Convert check key like '1_transport_apply_lag' to 'Transport Apply Lag'."""
    # Remove leading number and underscore
    parts = name.split('_', 1)
    if len(parts) == 2 and parts[0].isdigit():
        return parts[1].replace('_', ' ').title()
    return name.replace('_', ' ').title()


def _checks_section(title, checks):
    """Formatted check results section with clean Oracle output."""
    if not checks:
        return ''
    rows = []
    if isinstance(checks, dict):
        for name, data in checks.items():
            if isinstance(data, dict):
                status = 'PASS' if data.get('passed', True) else 'FAIL'
                display_name = _format_check_name(name)
                rows.append(f"[{status}] {display_name}")

                # Clean and show relevant output lines
                output_lines = _clean_oracle_output(data.get('output', ''))
                for line in output_lines[:5]:  # Max 5 lines per check
                    rows.append(f"       {line[:120]}")

                warning = data.get('warning', '')
                if warning:
                    rows.append(f"       >> WARNING: {warning}")
                note = data.get('note', '')
                if note:
                    rows.append(f"       >> NOTE: {note}")
                gap = data.get('gap', '')
                if gap and gap != '0':
                    rows.append(f"       >> GAP: {gap}")
                rows.append('')  # blank line between checks
            else:
                rows.append(f"{_format_check_name(name)}: {str(data)[:200]}")
    else:
        rows.append(str(checks)[:1500])
    return '\n' + _section(title, rows)


def _next_actions(op_type, stage, status, cfg):
    """Build context-specific next actions section."""
    actions = []

    if status == 'success':
        if 'failover' in op_type.lower() and 'pre_check' not in op_type.lower():
            actions = [
                f"1. Verify application connectivity to new primary ({cfg.get('standby_db_unique_name', '?')})",
                f"2. Update DNS/connection strings to point to new primary IP: {cfg.get('standby_ip', '?')}",
                f"3. Reinstate old primary as standby:",
                f"     a. Start old primary in MOUNT mode: STARTUP MOUNT",
                f"     b. DGMGRL> REINSTATE DATABASE {cfg.get('primary_db_unique_name', '?')};",
                f"     c. DGMGRL> SHOW CONFIGURATION; (verify SUCCESS)",
                f"4. Verify redo transport is active: DGMGRL> SHOW DATABASE VERBOSE {cfg.get('primary_db_unique_name', '?')};",
                f"5. Update monitoring/alerting for new primary/standby roles",
            ]
        elif 'switchover' in op_type.lower():
            actions = [
                f"1. Verify application connectivity to new primary ({cfg.get('standby_db_unique_name', '?')})",
                f"2. Update DNS/connection strings if not using DG Broker auto-redirect",
                f"3. Verify DG configuration: DGMGRL> SHOW CONFIGURATION;",
                f"4. Confirm transport/apply lag is 0: DGMGRL> SHOW DATABASE VERBOSE {cfg.get('primary_db_unique_name', '?')};",
                f"5. Run post-switchover application smoke tests",
                f"6. Update monitoring dashboards for new roles",
            ]
        elif 'pre_check' in op_type.lower():
            actions = [
                f"1. Pre-checks passed. Proceeding to execution automatically.",
                f"2. Monitor Step Functions console for execution progress.",
                f"3. Watch for next notification email.",
            ]

    elif status == 'failure':
        if stage == 'pre_checks' or stage == 'failover_pre_checks':
            actions = [
                "1. Review failed checks above and fix the root cause",
                "2. Common fixes:",
                "     - Transport/Apply Lag: Check network, redo transport, MRP process",
                "     - Flashback OFF: ALTER DATABASE FLASHBACK ON;",
                "     - FRA Space: Add space or clean old archivelogs: RMAN> DELETE ARCHIVELOG ALL COMPLETED BEFORE 'SYSDATE-2';",
                "     - Static Listener: Add _DGMGRL entry to listener.ora, then lsnrctl reload",
                "     - DG Config ERROR: DGMGRL> DISABLE/ENABLE DATABASE <db>;",
                "3. Re-run pre-checks: Start a new Step Functions execution",
            ]
        elif stage == 'switchover':
            actions = [
                "1. Check DGMGRL status: DGMGRL> SHOW CONFIGURATION;",
                "2. Check database roles: SELECT DATABASE_ROLE, OPEN_MODE FROM V$DATABASE; (on both)",
                "3. If roles are unchanged, investigate and retry switchover",
                "4. If roles are partially changed, DO NOT retry. Manual intervention required:",
                "     - DGMGRL> SHOW DATABASE <primary_db>;",
                "     - DGMGRL> SHOW DATABASE <standby_db>;",
                "5. Check alert logs: $ORACLE_BASE/diag/rdbms/<db>/trace/alert_<SID>.log",
            ]
        elif stage == 'failover_execution':
            actions = [
                "1. CRITICAL: Check current database roles on standby:",
                f"     sqlplus / as sysdba: SELECT DATABASE_ROLE, OPEN_MODE FROM V$DATABASE;",
                "2. If standby is now PRIMARY: failover partially succeeded, verify and open PDBs manually",
                "3. If standby is still PHYSICAL STANDBY: failover did not complete",
                f"     - DGMGRL> SHOW CONFIGURATION;",
                f"     - DGMGRL> SHOW DATABASE {cfg.get('standby_db_unique_name', '?')};",
                "4. Check standby alert log for errors",
                "5. Consider manual failover: DGMGRL> FAILOVER TO <standby_db> IMMEDIATE;",
            ]
        elif stage == 'dynamodb_write':
            actions = [
                "1. The operation itself SUCCEEDED. Only the DynamoDB audit record failed.",
                "2. Manually insert the record into the DR orchestration table if needed.",
                "3. No database action required.",
            ]
        elif stage == 'unhandled_error':
            actions = [
                "1. Check Step Functions execution history in AWS Console for full error details",
                "2. Check CloudWatch logs: /aws/lambda/OraDgAuto-*",
                "3. Verify database status: DGMGRL> SHOW CONFIGURATION;",
                "4. Check SSM Agent status on both instances: sudo systemctl status amazon-ssm-agent",
                "5. Verify network connectivity between instances (port 1521)",
            ]
        else:
            actions = [
                "1. Check Step Functions execution history for details",
                "2. Review CloudWatch logs for the failed Lambda",
                "3. Verify database status: DGMGRL> SHOW CONFIGURATION;",
            ]

    if not actions:
        return ''
    return '\n' + _section('NEXT ACTIONS', actions)


def lambda_handler(event, context):
    operation = event.get('operation', 'notify')
    op_type = event.get('type', 'unknown')
    cfg = event.get('config', {})
    print(f"[NOTIFICATION] operation={operation} type={op_type}")
    print(f"[NOTIFICATION] Event: {json.dumps(event, indent=2, default=str)}")

    cfg = _enrich_config(cfg)
    server_info = _server_info(cfg)
    customer = cfg.get('customer_name', 'N/A')

    # ── Approval Request ──────────────────────────────────────
    if operation == 'request_approval':
        precheck_results = event.get('precheck_results', {})
        execution_id = event.get('execution_id', 'unknown')
        checks = precheck_results.get('checks', {})

        body = (
            f"Data Guard {op_type} pre-checks have PASSED. Approval required to proceed.\n\n"
            f"{server_info}\n"
            f"\n{_section('EXECUTION', [f'Execution ID: {execution_id}'])}\n"
            f"{_checks_section('PRE-CHECK RESULTS', checks)}\n"
            f"{_next_actions(op_type, 'approval', 'success', cfg)}\n\n"
            f"To REJECT: Stop the Step Function execution in the AWS Console."
        )
        publish_sns(f'[{customer}] APPROVAL REQUIRED: DataGuard {op_type.upper()}', body)
        return {'status': 'APPROVAL_REQUESTED', 'execution_id': execution_id}

    # ── Success Notifications ─────────────────────────────────
    elif operation == 'notify_success':
        validation = event.get('validation', {})
        scn_data = validation.get('scn_data', {})
        checks = validation.get('checks', validation.get('failover_steps', {}))

        # Determine email title based on type
        titles = {
            'pre_checks': 'Pre-Checks PASSED',
            'failover_pre_checks': 'Failover Pre-Checks PASSED',
            'switchover': 'Switchover Complete',
            'failover': 'FAILOVER Complete',
        }
        title = titles.get(op_type, f'{op_type.upper()} Complete')

        role_changed = op_type in ('switchover', 'failover')
        body = f"Data Guard {title}\n\n{_server_info(cfg, show_role_change=role_changed)}\n"

        # Summary
        summary = validation.get('summary', 'N/A')
        body += f"\n{_section('SUMMARY', [summary])}\n"

        # RPO (failover only)
        if 'failover' in op_type.lower() and scn_data:
            body += _rpo_section(scn_data)
            body += _rto_section(scn_data)

        # Checks
        if checks:
            check_title = 'PRE-CHECK RESULTS' if 'pre_check' in op_type.lower() else 'EXECUTION DETAILS'
            body += _checks_section(check_title, checks)

        # Next actions
        body += _next_actions(op_type, '', 'success', cfg)

        publish_sns(f'[{customer}] SUCCESS: DataGuard {title}', body)
        return {'status': 'NOTIFIED', 'type': 'success'}

    # ── Failure Notifications ─────────────────────────────────
    elif operation == 'notify_failure':
        stage = event.get('stage', 'unknown')
        details = event.get('details', {})
        scn_data = details.get('scn_data', {})
        checks = details.get('checks', details.get('failover_steps', {}))

        # Determine email title
        stage_labels = {
            'pre_checks': 'Pre-Checks FAILED',
            'failover_pre_checks': 'Failover Pre-Checks FAILED',
            'switchover': 'Switchover FAILED',
            'failover_execution': 'FAILOVER FAILED',
            'dynamodb_write': 'DynamoDB Write FAILED (operation succeeded)',
            'unhandled_error': 'Unhandled Error',
            'post_checks': 'Post-Checks WARNING',
            'post_checks_error': 'Post-Checks Error',
        }
        title = stage_labels.get(stage, f'{op_type.upper()} FAILED - {stage}')

        body = f"Data Guard {title}\n\n{server_info}\n"

        # Summary if available
        summary = details.get('summary', details.get('message', details.get('error', '')))
        if summary:
            body += f"\n{_section('SUMMARY', [str(summary)[:500]])}\n"

        # RPO info (if available)
        if scn_data:
            rows = [
                f"Last SCN:                  {scn_data.get('current_scn', 'N/A')}",
                f"Last Applied Time:         {scn_data.get('last_applied_time', 'N/A')}",
                f"Archivelog Gap:            {scn_data.get('archivelog_gap', 'N/A')} sequences",
                f"Transport Lag:             {scn_data.get('transport_lag', 'N/A')}",
                f"Apply Lag:                 {scn_data.get('apply_lag', 'N/A')}",
                f"Estimated Data Loss:       {scn_data.get('estimated_data_loss', 'N/A')}",
            ]
            body += '\n' + _section('RPO INFORMATION (at time of failure)', rows)

        # Error details (exclude nested objects already shown)
        error_items = {k: v for k, v in details.items()
                       if k not in ('scn_data', 'checks', 'failover_steps', 'summary',
                                    'last_precheck_summary', 'last_precheck_checks')}
        if error_items:
            rows = []
            for k, v in error_items.items():
                rows.append(f"{k}: {str(v)[:300]}")
            body += '\n' + _section('ERROR DETAILS', rows)

        # Checks
        if checks:
            body += _checks_section('CHECK RESULTS', checks)

        # Retry info
        retry = details.get('retry_attempt')
        max_retries = details.get('max_retries')
        if retry is not None:
            body += f"\n{_section('RETRY STATUS', [f'Attempt: {retry} of {max_retries}'])}\n"

        # Next actions
        body += _next_actions(op_type, stage, 'failure', cfg)

        publish_sns(f'[{customer}] FAILED: DataGuard {title}', body)
        return {'status': 'NOTIFIED', 'type': 'failure', 'stage': stage}

    return {'status': 'UNKNOWN_OPERATION'}
