# Troubleshooting Guide

## Quick Diagnosis

| Symptom | Likely Cause | Section |
| ------- | ------------ | ------- |
| `ConnectTimeoutError` on SSM endpoint | Lambda and EC2 in different regions | [Cross-Region Timeout](#cross-region-timeout) |
| `AccessDenied` on `AssumeRole` | Trust policy misconfigured | [Cross-Account AssumeRole Denied](#cross-account-assumerole-denied) |
| `No password found in ora_secrets` | Secret not populated | [Secret Not Populated](#secrets-manager-secret-not-populated) |
| Pre-checks return `FAILED` | Oracle DG issue | [Pre-checks Failing](#pre-checks-failing) |
| `States.Timeout` after 900s | Lambda timeout / SSM unresponsive | [Lambda Timeout](#lambda-timeout) |
| DynamoDB write timeout | SG blocking Gateway Endpoint | [DynamoDB Gateway Endpoint](#dynamodb-gateway-endpoint-timeout) |
| Instance not reachable | SSM Agent offline | [SSM Agent Not Registered](#ssm-agent-not-registered) |
| `AlreadyExists` on deploy | Resources from previous deployment | [Redeployment Conflicts](#redeployment-conflicts) |

---

## SSM Agent Not Registered

**Symptom:** Pre-checks fail with "instance not reachable" or `DescribeInstanceInformation` returns empty list.

**Diagnosis:**

```bash
# Check if SSM Agent sees the instance
aws ssm describe-instance-information \
  --filters "Key=InstanceIds,Values=<INSTANCE_ID>" \
  --region ap-south-1 \
  --query "InstanceInformationList[].{Id:InstanceId,Status:PingStatus,Agent:AgentVersion}"
```

**Fixes:**

```bash
# On the EC2 instance - restart SSM Agent
sudo systemctl restart amazon-ssm-agent
sudo systemctl status amazon-ssm-agent

# Verify the instance can reach SSM service
curl -s https://ssm.ap-south-1.amazonaws.com
# Should return XML, not timeout

# Check instance profile has SSM permissions
aws iam list-attached-role-policies --role-name <INSTANCE_ROLE_NAME>
# Must include AmazonSSMManagedInstanceCore
```

**If instance is in a private subnet with no internet:**

The instance needs VPC Endpoints for:

- `com.amazonaws.ap-south-1.ssm`
- `com.amazonaws.ap-south-1.ssmmessages`
- `com.amazonaws.ap-south-1.ec2messages`

---

## Secrets Manager Secret Not Populated

**Symptom:** Lambda fails with `"No password found in ora_secrets"` or `"Missing required field: oracle_config_secret_name"`.

**Diagnosis:**

```bash
# Check if secret exists and has a value
aws secretsmanager get-secret-value \
  --secret-id "lab-secretsmanager-oracle-dg-aaa-dr-aps1" \
  --region ap-south-1 \
  --query "SecretString" --output text
```

**Fix:**

```bash
aws secretsmanager put-secret-value \
  --secret-id "lab-secretsmanager-oracle-dg-aaa-dr-aps1" \
  --secret-string '{"db_servers":[{"oracle_sid":"ora19c","standby_oracle_sid":"ora19cst","primary_db_unique_name":"ora19c","standby_db_unique_name":"ora19cst","ora_secrets":{"password":"<YOUR_SYS_PASSWORD>"}}]}' \
  --region ap-south-1
```

**Common mistakes:**

- Secret has the old flat format (`{"username":"SYS","password":"...","host":"..."}`) — this won't work. Use the `db_servers` format.
- Secret is in the wrong region (e.g., `us-east-2` when Lambda is in `ap-south-1`)
- `oracle_sid` in the secret doesn't match the `oracle_sid` in the payload

---

## Lambda Timeout

**Symptom:** Step Functions shows `States.Timeout` error or Lambda runs for 900 seconds.

**Possible causes:**

1. **SSM command hanging** — Oracle operation takes too long
2. **VPC Endpoint unreachable** — security group misconfiguration
3. **SSM Agent not responding** — agent crashed or instance rebooted

**Diagnosis:**

```bash
# Check CloudWatch logs for the Lambda
aws logs tail "/aws/lambda/lab-lambda-oracle-dg-prechecks-dr-aps1" \
  --region ap-south-1 --since 30m

# Check if SSM Agent is online
aws ssm describe-instance-information \
  --filters "Key=InstanceIds,Values=<INSTANCE_ID>" \
  --region ap-south-1
```

**Fix:**

- If SSM Agent issue: restart the agent on the EC2 instance
- If VPC Endpoint issue: check security groups (see [VPC Endpoint Issues](#vpc-endpoint-issues))
- If legitimate slow operation: increase `lambda_timeout_seconds` in `config/oracle-dg-automation.yaml`

---

## Cross-Region Timeout

**Symptom:** `ConnectTimeoutError` on endpoint URL like `https://ssm.ap-south-1.amazonaws.com/`

**Cause:** The Lambda's VPC is deployed in a different region than the Oracle EC2 instances. VPC Endpoints only resolve to the local region's services.

**Fix:** Deploy the stack in the **same region** as the Oracle EC2 instances.

```yaml
# config/oracle-dg-automation.yaml
globals:
  region: "ap-south-1"  # Must match EC2 instance region
```

Then redeploy:

```bash
cdk deploy
```

**For cross-region Data Guard** (primary region A, standby region B):

- Option 1: Add a NAT Gateway to the Lambda VPC (allows internet egress to reach any region)
- Option 2: Deploy separate stacks in each region

---

## Cross-Account AssumeRole Denied

**Symptom:** `AccessDenied when calling the AssumeRole operation`

**Diagnosis:**

```bash
# Check the trust policy on the cross-account role
aws iam get-role \
  --role-name "lab-iam-oracle-dg-cross-account-role" \
  --query "Role.AssumeRolePolicyDocument"
```

**Common causes:**

1. **ExternalId condition** — the trust policy requires an ExternalId but the code doesn't send one
2. **Wrong principal** — trust policy references wrong Lambda role ARN
3. **Lambda role missing STS permission** — the unified Lambda role doesn't have `sts:AssumeRole` for the target

**Fix:**

```bash
# Remove ExternalId and ensure correct principal
aws iam update-assume-role-policy \
  --role-name "lab-iam-oracle-dg-cross-account-role" \
  --policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"AWS":"arn:aws:iam::<LAMBDA_ACCOUNT_ID>:role/lab-iam-oracle-dg-role"},"Action":"sts:AssumeRole"}]}'
```

**Verify the Lambda role has STS permission** (check `iam/hrp-internal-iam-oracle-dg-role/resource-policy.json`):

```json
{
  "Sid": "STSAssumeRole",
  "Effect": "Allow",
  "Action": ["sts:AssumeRole"],
  "Resource": ["arn:aws:iam::*:role/*oracle-dg*"]
}
```

---

## DynamoDB Gateway Endpoint Timeout

**Symptom:** Switchover/failover succeeds but logs show `DynamoDB write failed: Connect timeout on endpoint URL: "https://dynamodb.<region>.amazonaws.com/"`

**Cause:** The Lambda security group was blocking outbound traffic to the DynamoDB Gateway Endpoint. Gateway Endpoints use prefix lists (routed via route tables), not the Interface Endpoint security group.

**Fix:** The Lambda SG must allow outbound HTTPS (`0.0.0.0/0:443`). Since the VPC has no internet gateway, this traffic can only reach:

- Interface VPC Endpoints (via endpoint SG)
- DynamoDB Gateway Endpoint (via prefix list route)

This is already fixed in the current CDK stack. If you still see this error after deploying:

```bash
# Verify the Lambda SG has the egress rule
aws ec2 describe-security-groups \
  --filters "Name=group-name,Values=*LambdaSG*" \
  --region ap-south-1 \
  --query "SecurityGroups[].IpPermissionsEgress"
```

Should show an egress rule for `0.0.0.0/0` on port 443.

---

## Pre-checks Failing

**Symptom:** Pre-checks return `FAILED` status, switchover/failover does not proceed.

**Diagnosis:** Check the Step Functions execution output — it includes detailed results for each check showing which ones failed and their Oracle output.

**Common fixes:**

| Check | Symptom | Fix |
| ----- | ------- | --- |
| Transport/Apply Lag | Lag > 0 seconds | Check redo transport: `DGMGRL> SHOW DATABASE <standby>;` Verify MRP is running. |
| Flashback OFF | `FLASHBACK_ON = NO` on standby | Stop MRP, enable flashback, restart MRP: |

```sql
-- On standby as sysdba
ALTER DATABASE RECOVER MANAGED STANDBY DATABASE CANCEL;
ALTER DATABASE FLASHBACK ON;
ALTER DATABASE RECOVER MANAGED STANDBY DATABASE DISCONNECT FROM SESSION;
```

| Check | Symptom | Fix |
| ----- | ------- | --- |
| Static Listener | No `_DGMGRL` entry found | Add entry to `listener.ora`, then `lsnrctl reload` |
| DG Config ERROR | Configuration status not SUCCESS | Disable and re-enable: `DGMGRL> DISABLE DATABASE <db>; ENABLE DATABASE <db>;` |
| Archive Log Gap | Gap > 0 | Check network, verify redo transport. If gap is unresolvable (archive logs deleted), rebuild standby. |
| Standby not APPLY | OPEN_MODE not `READ ONLY WITH APPLY` | Start MRP: `ALTER DATABASE RECOVER MANAGED STANDBY DATABASE DISCONNECT FROM SESSION;` |
| DG Broker disabled | Member shows `(disabled)` | Enable: `DGMGRL> ENABLE DATABASE <db>;` |
| VALIDATE fails | `Ready for Switchover: No` | Run `DGMGRL> SHOW DATABASE VERBOSE <db>;` to see the specific blocker |

---

## VPC Endpoint Issues

**Symptom:** Lambda times out or gets connection errors when calling AWS services (SSM, Secrets Manager, SNS, etc.)

**Diagnosis:**

```bash
# Check Lambda SG egress rules
aws ec2 describe-security-groups \
  --filters "Name=group-name,Values=*LambdaSG*" \
  --region ap-south-1 \
  --query "SecurityGroups[].{Id:GroupId,Egress:IpPermissionsEgress}"

# Check Endpoint SG ingress rules
aws ec2 describe-security-groups \
  --filters "Name=group-name,Values=*VpcEndpointSG*" \
  --region ap-south-1 \
  --query "SecurityGroups[].{Id:GroupId,Ingress:IpPermissions}"

# List VPC endpoints
aws ec2 describe-vpc-endpoints \
  --region ap-south-1 \
  --query "VpcEndpoints[].{Service:ServiceName,State:State,Subnets:SubnetIds}"
```

**Fixes:**

- Endpoint SG must allow **inbound 443** from Lambda SG
- Lambda SG must allow **outbound 443** to Endpoint SG
- Endpoints must be in the **same subnets** as the Lambda
- Interface endpoints must have `PrivateDnsEnabled: true`

---

## Redeployment Conflicts

**Symptom:** `cdk deploy` fails with `AlreadyExists` errors for IAM roles or Secrets Manager secrets.

**Cause:** IAM roles are global (not regional). Secrets Manager secrets with `RemovalPolicy.RETAIN` survive stack deletion. If you destroyed a stack and redeployed to a different region, these resources persist.

**Fix:**

```bash
# Delete IAM roles (find inline policies first)
aws iam list-role-policies --role-name "lab-iam-oracle-dg-role" \
  --query "PolicyNames" --output text | xargs -I {} \
  aws iam delete-role-policy --role-name "lab-iam-oracle-dg-role" --policy-name "{}"

aws iam list-attached-role-policies --role-name "lab-iam-oracle-dg-role" \
  --query "AttachedPolicies[].PolicyArn" --output text | xargs -I {} \
  aws iam detach-role-policy --role-name "lab-iam-oracle-dg-role" --policy-arn "{}"

aws iam delete-role --role-name "lab-iam-oracle-dg-role"

# Repeat for other roles:
# lab-iam-oracle-dg-sfn-switchover-role
# lab-iam-oracle-dg-sfn-failover-role

# Delete retained secrets
aws secretsmanager delete-secret \
  --secret-id "lab-secretsmanager-oracle-dg-aaa-dr-aps1" \
  --force-delete-without-recovery \
  --region ap-south-1
```

**If stack is stuck in ROLLBACK_IN_PROGRESS:**

```bash
aws cloudformation delete-stack \
  --stack-name "OracleDataGuardAutomationStack" \
  --region ap-south-1

aws cloudformation wait stack-delete-complete \
  --stack-name "OracleDataGuardAutomationStack" \
  --region ap-south-1
```

---

## Switchover Succeeded But Step Functions Shows Failed

**Symptom:** Oracle roles flipped correctly but Step Functions execution shows FAILED.

**Possible causes:**

- DynamoDB audit write timed out (non-critical, the switchover itself worked)
- Notification Lambda timed out after the switchover completed
- Post-switchover verification timed out

**Diagnosis:**

```bash
# Check actual database roles
aws ssm send-command \
  --instance-ids "<PRIMARY_INSTANCE_ID>" \
  --document-name "AWS-RunShellScript" \
  --parameters '{"commands":["sudo su - oracle -c \"export ORACLE_HOME=/u01/app/oracle/product/19.0/db_1; export ORACLE_SID=<SID>; export PATH=\\$ORACLE_HOME/bin:\\$PATH; echo -e \\\"SELECT DATABASE_ROLE, OPEN_MODE FROM V\\\\\\$DATABASE;\\nexit;\\\" | sqlplus -s / as sysdba\""]}' \
  --region ap-south-1
```

If roles have flipped, the switchover worked regardless of what Step Functions reports.

---

## Standby Has Unresolvable Archive Log Gap

**Symptom:** DG Broker shows `ORA-16724: cannot resolve gap` or `UNRESOLVABLE GAP`.

**Cause:** The standby was down for an extended period and the missing archive logs have been deleted from the primary.

**Fix:** Rebuild the standby:

1. Create a standby control file on primary:

   ```sql
   ALTER DATABASE CREATE STANDBY CONTROLFILE AS '/tmp/standby_ctl.ctl';
   ```

2. Copy it to standby:

   ```bash
   scp /tmp/standby_ctl.ctl oracle@<STANDBY_IP>:/tmp/standby_ctl.ctl
   ```

3. On standby — shutdown, replace control files, mount, start MRP:

   ```sql
   SHUTDOWN ABORT;
   -- Copy control file to both locations
   -- (e.g., /u01/app/oracle/oradata/ora19cst/control01.ctl and control02.ctl)
   STARTUP MOUNT;
   ALTER DATABASE OPEN READ ONLY;
   ALTER DATABASE RECOVER MANAGED STANDBY DATABASE DISCONNECT FROM SESSION;
   ```

4. Re-enable in DG Broker from primary:

   ```bash
   dgmgrl / "enable database ora19cst;"
   dgmgrl / "show configuration;"
   ```

Note: This only works if the datafiles on the standby are relatively recent. If the gap is very large (weeks/months), you may need a full RMAN duplicate rebuild.
