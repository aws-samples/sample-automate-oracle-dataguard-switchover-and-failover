# Oracle Data Guard Automation

> ⚠️ **Important**: This project is provided as sample code for educational and demonstration purposes.
> It is NOT intended for direct production deployment without additional security hardening.
> See [SECURITY.md](SECURITY.md) for production recommendations.

Automated Oracle Data Guard switchover and failover orchestration using AWS Step Functions, Lambda, and SSM Run Command.

## Constraints and Limitations

Before adopting this solution, review these constraints:

| Constraint | Details |
| ---------- | ------- |
| **Same-region only** | The Lambda stack and Oracle EC2 instances must be in the **same AWS region**. The Lambda VPC uses isolated subnets with VPC Endpoints, which only resolve to the local region's AWS services. Cross-region calls (e.g., Lambda in `us-east-2` calling SSM in `ap-south-1`) will timeout. |
| **Cross-region DR** | For cross-region Data Guard setups (primary in region A, standby in region B), you must either: (1) add a NAT Gateway to the Lambda VPC for internet egress, or (2) deploy separate stacks in each region. |
| **Cross-account supported** | The Lambda can manage EC2 instances in a different AWS account, provided both accounts are in the **same region**. The Lambda assumes a cross-account role via STS. |
| **SSM Agent required** | Both Oracle EC2 instances must have SSM Agent installed, running, and registered. The Lambda does NOT connect directly to Oracle — it uses SSM Run Command exclusively. |
| **No direct DB connection** | The solution connects to Oracle via `sqlplus / as sysdba` (OS authentication) and DGMGRL locally on the EC2 instance. No JDBC/ODBC/network DB connection is made. Port 1521 is not required between Lambda and Oracle. |
| **SYS password in Secrets Manager** | Only the SYS password is stored in Secrets Manager. All other config (instance IDs, regions, oracle_home, SIDs) comes from the Step Functions input payload. |
| **Oracle 19c+** | Tested with Oracle Database 19c. DGMGRL commands and SQL syntax assume 19c or later. |
| **Single-instance Data Guard** | Designed for single-instance Oracle (not RAC). Each payload handles one primary + one standby pair. |

## Architecture

This solution deploys a fully self-contained stack that automates Oracle Data Guard operations:

```text
Step Functions (Switchover / Failover)
    │
    ├── Pre-checks Lambda ──── SSM Run Command ──── Oracle Primary (EC2)
    ├── Switchover Lambda ──── SSM Run Command ──── Oracle Standby (EC2)
    ├── Post-checks Lambda
    ├── Failover Lambda
    └── Notification Lambda ── SNS
```

**How SSM Run Command works (cross-account):**

```text
Account A (Lambda)                   AWS SSM Service              Account B (Oracle EC2)
                                     (same region)
┌──────────────────┐               ┌──────────────┐            ┌──────────────────────┐
│ Lambda           │               │              │            │ SSM Agent on EC2     │
│   │              │  API call     │   SSM        │  Agent     │   │                  │
│   ▼              │──────────────►│   Service    │◄───────────│   ▼                  │
│ VPC Endpoint     │               │              │  polls     │ Internet / VPC       │
│ (Account A VPC)  │               │              │  for work  │ Endpoint (Acct B)    │
└──────────────────┘               └──────────────┘            └──────────────────────┘
```

The Lambda and EC2 instances never communicate directly. SSM Service acts as the intermediary.

**Infrastructure created:**

- VPC with isolated private subnets (no internet access)
- VPC Endpoints for all AWS services (SSM, EC2, Secrets Manager, SNS, STS, DynamoDB, CloudWatch Logs)
- Security groups (Lambda SG + Endpoint SG)
- Lambda functions (5) with shared helper layer
- Step Functions state machines (switchover + failover)
- IAM roles (unified Lambda role + per-workflow Step Functions roles)
- Secrets Manager secrets (one per customer)
- CloudWatch log groups for Step Functions

## Prerequisites

### Development Machine

- Python 3.12+
- Node.js 18+ (required for AWS CDK CLI)
- AWS CDK CLI: `npm install -g aws-cdk`
- AWS CLI configured with credentials (`aws configure` or environment variables)
- Sufficient IAM permissions to create: VPC, Lambda, Step Functions, IAM roles, DynamoDB, SNS, Secrets Manager, CloudWatch Logs

### Oracle EC2 Instances (Primary and Standby)

The following must be in place on both Oracle EC2 instances before running the automation:

#### SSM Agent

1. **SSM Agent installed and running:**

   ```bash
   # Check SSM Agent status
   sudo systemctl status amazon-ssm-agent

   # Install if missing (Amazon Linux 2 / RHEL)
   sudo yum install -y amazon-ssm-agent
   sudo systemctl enable amazon-ssm-agent
   sudo systemctl start amazon-ssm-agent
   ```

2. **EC2 instance profile with SSM permissions:**

   Attach the AWS managed policy `AmazonSSMManagedInstanceCore` to the instance's IAM role. This allows the SSM Agent to register and receive commands.

3. **Verify SSM registration:**

   ```bash
   # From your workstation (replace instance ID and region)
   aws ssm describe-instance-information \
     --filters "Key=InstanceIds,Values=i-0abc123def456" \
     --region ap-south-1

   # PingStatus must be "Online"
   ```

4. **Network connectivity for SSM Agent:**
   - If the Oracle EC2 instances have internet access: SSM Agent connects to the SSM service endpoints directly.
   - If the Oracle EC2 instances are in a private subnet with no internet: Create VPC Endpoints for `ssm`, `ssmmessages`, and `ec2messages` in that VPC.

#### Oracle Database

1. **Data Guard Broker configured and running** on both primary and standby:

   ```bash
   # As oracle user, verify broker status
   dgmgrl / "show configuration;"
   # Expected: SUCCESS status, both databases listed without errors
   ```

2. **`oracle` OS user exists** and owns `ORACLE_HOME`:

   ```bash
   ls -la /u01/app/oracle/product/19.0/db_1/bin/sqlplus
   # Must be owned by oracle:oinstall (or oracle:dba)
   ```

3. **Flashback enabled** on both primary and standby:

   ```sql
   -- As sysdba
   SELECT FLASHBACK_ON FROM V$DATABASE;
   -- Must return YES on BOTH primary and standby

   -- If not enabled on standby (requires stopping MRP first):
   ALTER DATABASE RECOVER MANAGED STANDBY DATABASE CANCEL;
   ALTER DATABASE FLASHBACK ON;
   ALTER DATABASE RECOVER MANAGED STANDBY DATABASE DISCONNECT FROM SESSION;
   ```

4. **Static listener configured** with `_DGMGRL` entry on both servers:

   ```bash
   # Check listener.ora for _DGMGRL static registration
   cat $ORACLE_HOME/network/admin/listener.ora | grep -A5 _DGMGRL
   ```

   Example `listener.ora` entry:

   ```text
   SID_LIST_LISTENER =
     (SID_LIST =
       (SID_DESC =
         (GLOBAL_DBNAME = ora19c_DGMGRL)
         (ORACLE_HOME = /u01/app/oracle/product/19.0/db_1)
         (SID_NAME = ora19c)
       )
     )
   ```

5. **Standby database in correct state:**

   ```sql
   -- On standby, as sysdba
   SELECT DATABASE_ROLE, OPEN_MODE FROM V$DATABASE;
   -- Expected: PHYSICAL STANDBY | READ ONLY WITH APPLY
   ```

6. **SYS password known** — you will store this in Secrets Manager after deployment.

7. **`sudo su - oracle`** must work without a password prompt from the SSM Agent user (typically `ssm-user` or `root`). Verify:

   ```bash
   # As root or ssm-user
   sudo su - oracle -c 'echo $ORACLE_HOME'
   # Should print the ORACLE_HOME path without prompting for password
   ```

8. **Find your ORACLE_HOME path** — needed for the execution payload:

   ```bash
   # As oracle user
   echo $ORACLE_HOME
   # Or check oratab
   cat /etc/oratab
   ```

## Deployment

### First-Time Setup

```bash
# Clone the repo
git clone <repo-url>
cd oracle-datagaurd

# Create virtual environment and install dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Bootstrap CDK (first time only, per account/region)
cdk bootstrap aws://<ACCOUNT_ID>/<REGION>

# Synthesize CloudFormation template (validates without deploying)
cdk synth

# Deploy
cdk deploy
```

### Returning to an Existing Clone

If you already have the repo cloned and the stack deployed, activate the existing virtual environment before running any CDK commands:

```bash
cd oracle-datagaurd

# Activate the existing virtual environment
source .venv/bin/activate

# Ensure your AWS credentials are loaded for the correct account
export CDK_DEFAULT_ACCOUNT=<ACCOUNT_ID>
# Or use a named profile:
export AWS_PROFILE=<your-profile>

# Now you can run CDK commands
cdk diff      # Preview changes
cdk synth     # Generate template
cdk deploy    # Deploy updates
```

**Note:** The deployment region is set in `config/oracle-dg-automation.yaml` (`globals.region`). The account is read from the `CDK_DEFAULT_ACCOUNT` environment variable or your active AWS CLI profile. You do not need to pass `--region` or `--profile` to CDK commands.

If `source .venv/bin/activate` fails or you get `ModuleNotFoundError`, recreate the venv:

```bash
rm -rf .venv
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Post-Deployment Setup

### 1. Populate Secrets Manager

After deployment, the stack creates empty Secrets Manager secrets. You must populate them with the Oracle SYS password.

Secret name pattern:

```text
<bu>-secretsmanager-oracle-dg-<customer>-dr-<region_suffix>
```

Example: `lab-secretsmanager-oracle-dg-aaa-dr-aps1`

**Required secret format (JSON):**

```json
{
  "db_servers": [
    {
      "oracle_sid": "ora19c",
      "standby_oracle_sid": "ora19cst",
      "primary_db_unique_name": "ora19c",
      "standby_db_unique_name": "ora19cst",
      "ora_secrets": {
        "password": "<SYS_PASSWORD>"
      }
    }
  ]
}
```

The `oracle_sid` field is used to match the correct entry when multiple databases exist in one secret. The only value the automation actually pulls from the secret is `ora_secrets.password`. All other config comes from the Step Functions input payload.

**To populate via AWS CLI:**

```bash
aws secretsmanager put-secret-value \
  --secret-id "lab-secretsmanager-oracle-dg-aaa-dr-aps1" \
  --secret-string '{"db_servers":[{"oracle_sid":"ora19c","standby_oracle_sid":"ora19cst","primary_db_unique_name":"ora19c","standby_db_unique_name":"ora19cst","ora_secrets":{"password":"YourSysPassword123"}}]}' \
  --region ap-south-1
```

**Multi-database secret** (if a customer has multiple Oracle databases):

```json
{
  "db_servers": [
    {
      "oracle_sid": "ora19c",
      "standby_oracle_sid": "ora19cst",
      "primary_db_unique_name": "ora19c",
      "standby_db_unique_name": "ora19cst",
      "ora_secrets": { "password": "password_for_ora19c" }
    },
    {
      "oracle_sid": "FINDB",
      "standby_oracle_sid": "FINDBDR",
      "primary_db_unique_name": "FINDB_PRIMARY",
      "standby_db_unique_name": "FINDB_STANDBY",
      "ora_secrets": { "password": "password_for_FINDB" }
    }
  ]
}
```

### 2. Subscribe to SNS Notifications

The stack creates an SNS topic but does not add subscribers. Subscribe your DBA team's email:

```bash
aws sns subscribe \
  --topic-arn "arn:aws:sns:ap-south-1:<ACCOUNT_ID>:lab-sns-dr-orchestration-status-notifications-aps1" \
  --protocol email \
  --notification-endpoint "dba-team@yourcompany.com" \
  --region ap-south-1
```

After running this command, check the email inbox and **confirm the subscription** by clicking the confirmation link. Notifications will not be delivered until the subscription is confirmed.

### 3. Verify Deployment

Run these checks to confirm everything is wired correctly:

```bash
# Verify Lambdas exist
aws lambda list-functions --region ap-south-1 \
  --query "Functions[?contains(FunctionName, 'oracle-dg')].FunctionName" --output table

# Verify Step Functions state machines
aws stepfunctions list-state-machines --region ap-south-1 \
  --query "stateMachines[?contains(name, 'oracle-dg')].name" --output table

# Verify DynamoDB table
aws dynamodb describe-table \
  --table-name "lab-dynamodb-oracle-dg-replication-dr-aps1" \
  --region ap-south-1 --query "Table.TableStatus"

# Verify SNS topic
aws sns list-topics --region ap-south-1 \
  --query "Topics[?contains(TopicArn, 'oracle') || contains(TopicArn, 'dr-orchestration')]"

# Test SSM connectivity to Oracle instances
aws ssm describe-instance-information \
  --filters "Key=InstanceIds,Values=<PRIMARY_INSTANCE_ID>,<STANDBY_INSTANCE_ID>" \
  --region ap-south-1 \
  --query "InstanceInformationList[].{Id:InstanceId,Status:PingStatus}" --output table
```

### 4. Verify DG Configuration is Healthy

Before triggering any workflow, confirm Data Guard is in a healthy state:

```bash
aws ssm send-command \
  --instance-ids "<PRIMARY_INSTANCE_ID>" \
  --document-name "AWS-RunShellScript" \
  --parameters '{"commands":["sudo su - oracle -c \"export ORACLE_HOME=<YOUR_ORACLE_HOME>; export ORACLE_SID=<YOUR_PRIMARY_SID>; export PATH=\\$ORACLE_HOME/bin:\\$PATH; dgmgrl / \\\"show configuration;\\\"\""]}' \
  --region ap-south-1
```

Expected output:

- Both databases listed
- No `(disabled)` tags
- Configuration Status: `SUCCESS`

## Configuration

All configuration is in `config/oracle-dg-automation.yaml`. Key settings:

| Setting | Description |
| ------- | ----------- |
| `globals.region` | AWS region for deployment (must match EC2 instance region) |
| `globals.stack_name` | CloudFormation stack name |
| `business_units` | List of BUs (creates DynamoDB table per BU) |
| `customers` | List of customers (creates Secrets Manager secret per customer) |
| `lambda_timeout_seconds` | Lambda timeout (default: 900s) |
| `lambda_memory_mb` | Lambda memory (default: 256 MB) |

**Region suffix mapping** (used in resource names):

| Region | Suffix |
| ------ | ------ |
| us-east-1 | use1 |
| us-east-2 | use2 |
| us-west-1 | usw1 |
| us-west-2 | usw2 |
| ap-south-1 | aps1 |
| eu-west-1 | euw1 |

## Running a Switchover

Start the switchover Step Functions execution with this input payload:

```json
{
  "operation": "switchover",
  "config": {
    "customer_name": "aaa",
    "business_unit": "lab",
    "primary_server": "<PRIMARY_EC2_INSTANCE_ID>",
    "standby_server": "<STANDBY_EC2_INSTANCE_ID>",
    "source_region": "ap-south-1",
    "target_region": "ap-south-1",
    "oracle_home": "/u01/app/oracle/product/19.0/db_1",
    "oracle_sid": "ora19c",
    "standby_oracle_sid": "ora19cst",
    "primary_db_unique_name": "ora19c",
    "standby_db_unique_name": "ora19cst",
    "oracle_config_secret_name": "lab-secretsmanager-oracle-dg-aaa-dr-aps1"
  }
}
```

**Payload field reference:**

| Field | Description | Where to find it |
| ----- | ----------- | ---------------- |
| `customer_name` | Customer identifier (matches secret name) | From config YAML `customers` list |
| `business_unit` | Business unit (matches resource prefix) | From config YAML `business_units` list |
| `primary_server` | EC2 instance ID of current primary | AWS Console or `aws ec2 describe-instances` |
| `standby_server` | EC2 instance ID of current standby | AWS Console or `aws ec2 describe-instances` |
| `source_region` | Region where primary runs | Same as `globals.region` for same-region setups |
| `target_region` | Region where standby runs | Same as `globals.region` for same-region setups |
| `oracle_home` | Path to Oracle installation | Run `echo $ORACLE_HOME` on the instance |
| `oracle_sid` | Primary database SID | Run `echo $ORACLE_SID` on primary |
| `standby_oracle_sid` | Standby database SID | Run `echo $ORACLE_SID` on standby |
| `primary_db_unique_name` | Primary db_unique_name | `SHOW PARAMETER db_unique_name` on primary |
| `standby_db_unique_name` | Standby db_unique_name | `SHOW PARAMETER db_unique_name` on standby |
| `oracle_config_secret_name` | Secrets Manager secret name | From deployment output (see naming convention) |
| `cross_account_role_arn` | (Optional) Cross-account role ARN | See Cross-Account Access section |

**Via AWS CLI:**

```bash
aws stepfunctions start-execution \
  --state-machine-arn "arn:aws:states:ap-south-1:<ACCOUNT_ID>:stateMachine:lab-sfn-oracle-dg-switchover-dr-aps1" \
  --input '{"operation":"switchover","config":{"customer_name":"aaa","business_unit":"lab","primary_server":"i-0abc123","standby_server":"i-0def456","source_region":"ap-south-1","target_region":"ap-south-1","oracle_home":"/u01/app/oracle/product/19.0/db_1","oracle_sid":"ora19c","standby_oracle_sid":"ora19cst","primary_db_unique_name":"ora19c","standby_db_unique_name":"ora19cst","oracle_config_secret_name":"lab-secretsmanager-oracle-dg-aaa-dr-aps1"}}' \
  --region ap-south-1
```

**Workflow:**

1. Runs 12 pre-checks (transport lag, flashback, listener, FRA, archive gap, DG config, validate database, etc.)
2. Sends SNS notification with pre-check results
3. Executes DGMGRL switchover
4. Verifies role change and starts MRP on new standby
5. Sends SNS notification with final status

### Verifying Switchover Success

After the Step Functions execution completes, verify the roles have flipped:

```bash
# Check the OLD primary (should now be PHYSICAL STANDBY)
aws ssm send-command \
  --instance-ids "<OLD_PRIMARY_INSTANCE_ID>" \
  --document-name "AWS-RunShellScript" \
  --parameters '{"commands":["sudo su - oracle -c \"export ORACLE_HOME=/u01/app/oracle/product/19.0/db_1; export ORACLE_SID=<OLD_PRIMARY_SID>; export PATH=\\$ORACLE_HOME/bin:\\$PATH; echo -e \\\"SELECT DATABASE_ROLE, OPEN_MODE FROM V\\\\\\$DATABASE;\\nexit;\\\" | sqlplus -s / as sysdba\""]}' \
  --region ap-south-1

# Check the OLD standby (should now be PRIMARY)
aws ssm send-command \
  --instance-ids "<OLD_STANDBY_INSTANCE_ID>" \
  --document-name "AWS-RunShellScript" \
  --parameters '{"commands":["sudo su - oracle -c \"export ORACLE_HOME=/u01/app/oracle/product/19.0/db_1; export ORACLE_SID=<OLD_STANDBY_SID>; export PATH=\\$ORACLE_HOME/bin:\\$PATH; echo -e \\\"SELECT DATABASE_ROLE, OPEN_MODE FROM V\\\\\\$DATABASE;\\nexit;\\\" | sqlplus -s / as sysdba\""]}' \
  --region ap-south-1
```

**Expected results after successful switchover:**

| Instance | Expected Role | Expected Open Mode |
| -------- | ------------- | ------------------ |
| Old primary | `PHYSICAL STANDBY` | `READ ONLY WITH APPLY` |
| Old standby | `PRIMARY` | `READ WRITE` |

You can also verify via DG Broker from the new primary:

```bash
aws ssm send-command \
  --instance-ids "<NEW_PRIMARY_INSTANCE_ID>" \
  --document-name "AWS-RunShellScript" \
  --parameters '{"commands":["sudo su - oracle -c \"export ORACLE_HOME=/u01/app/oracle/product/19.0/db_1; export ORACLE_SID=<NEW_PRIMARY_SID>; export PATH=\\$ORACLE_HOME/bin:\\$PATH; dgmgrl / \\\"show configuration;\\\"\""]}' \
  --region ap-south-1
```

Expected: Both databases listed, Configuration Status: `SUCCESS`.

## Running a Failover

Start the failover Step Functions execution with this input payload:

```json
{
  "operation": "failover",
  "config": {
    "customer_name": "aaa",
    "business_unit": "lab",
    "primary_server": "<PRIMARY_EC2_INSTANCE_ID>",
    "standby_server": "<STANDBY_EC2_INSTANCE_ID>",
    "source_region": "ap-south-1",
    "target_region": "ap-south-1",
    "oracle_home": "/u01/app/oracle/product/19.0/db_1",
    "oracle_sid": "ora19c",
    "standby_oracle_sid": "ora19cst",
    "primary_db_unique_name": "ora19c",
    "standby_db_unique_name": "ora19cst",
    "oracle_config_secret_name": "lab-secretsmanager-oracle-dg-aaa-dr-aps1"
  }
}
```

**Via AWS CLI:**

```bash
aws stepfunctions start-execution \
  --state-machine-arn "arn:aws:states:ap-south-1:<ACCOUNT_ID>:stateMachine:lab-sfn-oracle-dg-failover-dr-aps1" \
  --input '{"operation":"failover","config":{"customer_name":"aaa","business_unit":"lab","primary_server":"i-0abc123","standby_server":"i-0def456","source_region":"ap-south-1","target_region":"ap-south-1","oracle_home":"/u01/app/oracle/product/19.0/db_1","oracle_sid":"ora19c","standby_oracle_sid":"ora19cst","primary_db_unique_name":"ora19c","standby_db_unique_name":"ora19cst","oracle_config_secret_name":"lab-secretsmanager-oracle-dg-aaa-dr-aps1"}}' \
  --region ap-south-1
```

**Workflow:**

1. Checks if primary is reachable via SSM
2. Runs failover pre-checks on standby
3. Sends SNS notification with pre-check results and SCN data
4. Executes DGMGRL failover (or SQL-based activation if DG broker unavailable)
5. Opens PDBs on new primary
6. Tracks RTO/RPO metrics
7. Sends SNS notification with failover status, RPO, and RTO

## Pre-checks Performed

| # | Check | Mandatory |
| --- | --- | --- |
| 1 | Transport Lag and Apply Lag (must be 0) | Yes |
| 2 | Protection Mode (MAXIMUM AVAILABILITY/PERFORMANCE) | Yes |
| 3 | Active Sessions / Blocking Locks | No (informational) |
| 4 | Static Listener Configuration (_DGMGRL entry) | Yes |
| 5 | Flashback Retention and FRA Space | No (informational) |
| 6 | Flashback Status (must be ON) | Yes |
| 7 | Standby Database Status (READ ONLY WITH APPLY) | Yes |
| 8 | PDB Status | No (informational) |
| 9 | Archive Log Gap (must be 0) | Yes |
| 10 | db_unique_name and db_name Parameters | No (informational) |
| 11 | DGMGRL Configuration Status (SUCCESS) | Yes (switchover) |
| 12 | VALIDATE DATABASE (Ready for Switchover/Failover) | Yes |

## Cross-Account Access (Optional)

If the Oracle EC2 instances are in a different AWS account from where the Lambdas run, you need to create a cross-account IAM role in the target account and pass its ARN in the payload.

**Requirement:** Both accounts must be in the **same AWS region**. The Lambda's VPC endpoints only resolve to the local region's SSM service.

### How Cross-Account Works

```text
Account A (Lambda)                   SSM Service (regional)       Account B (Oracle EC2)
                                     (shared across accounts)
┌──────────────────┐               ┌──────────────────┐         ┌──────────────────────┐
│ Lambda assumes   │  STS          │                  │         │ SSM Agent polls for  │
│ role in Acct B   │──────────►    │  Receives cmd    │         │ commands and executes │
│                  │               │  from Acct B     │◄────────│ them locally          │
│ Calls SSM with   │──────────►    │  credentials     │         │                      │
│ Acct B creds    │               │                  │─────────►│                      │
└──────────────────┘               └──────────────────┘         └──────────────────────┘
```

The Lambda and EC2 never communicate directly. Both talk to the same regional SSM service — Lambda as the API caller, SSM Agent as the command executor.

### Step 1: Create the Role in the Target Account

**Role name:** `lab-iam-oracle-dg-cross-account-role`

**Trust policy** — see [`docs/cross-account-role/trust-policy.json`](docs/cross-account-role/trust-policy.json):

Allows the Lambda execution role in the source account to assume this role.

**Resource policy** — see [`docs/cross-account-role/resource-policy.json`](docs/cross-account-role/resource-policy.json):

Grants the minimum permissions needed: SSM Run Command, SSM GetCommandInvocation, SSM DescribeInstanceInformation, and EC2 DescribeInstances.

Replace `<LAMBDA_ACCOUNT_ID>` and `<TARGET_ACCOUNT_ID>` with your actual account IDs before applying.

**Important:** Do NOT add an `ExternalId` condition unless you also update `ssm_helper.py` to pass it. The code does not send an ExternalId by default.

### Step 2: Create via AWS CLI

```bash
# Create the role with trust policy
aws iam create-role \
  --role-name "lab-iam-oracle-dg-cross-account-role" \
  --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"AWS":"arn:aws:iam::<LAMBDA_ACCOUNT_ID>:role/lab-iam-oracle-dg-role"},"Action":"sts:AssumeRole"}]}'

# Attach the inline policy
aws iam put-role-policy \
  --role-name "lab-iam-oracle-dg-cross-account-role" \
  --policy-name "OracleDGCrossAccountAccess" \
  --policy-document '{"Version":"2012-10-17","Statement":[{"Sid":"SSM","Effect":"Allow","Action":["ssm:SendCommand","ssm:GetCommandInvocation","ssm:DescribeInstanceInformation"],"Resource":"*"},{"Sid":"EC2","Effect":"Allow","Action":["ec2:DescribeInstances"],"Resource":"*"}]}'
```

### Step 3: Use in Payload

Add `cross_account_role_arn` to the Step Functions input:

```json
{
  "operation": "switchover",
  "config": {
    "cross_account_role_arn": "arn:aws:iam::<TARGET_ACCOUNT_ID>:role/lab-iam-oracle-dg-cross-account-role",
    "customer_name": "aaa",
    "primary_server": "i-0abc123...",
    "standby_server": "i-0def456...",
    "..."
  }
}
```

If `cross_account_role_arn` is not provided, everything runs same-account using the Lambda's own role.

### Target Account Requirements

- Oracle EC2 instances must have SSM Agent installed and registered
- EC2 instance profile must include `AmazonSSMManagedInstanceCore`
- SSM Agent must be able to reach SSM service endpoints (via internet or VPC Endpoints for `ssm`, `ssmmessages`, `ec2messages` in the target account's VPC)
- The cross-account role must trust the Lambda's role ARN (no ExternalId condition)

## DynamoDB Audit Table

The stack creates a DynamoDB table to track DR operation history:

- **Table name:** `lab-dynamodb-oracle-dg-replication-dr-aps1`
- **Partition key:** `db_server_name` (String) — the hostname of the Oracle server
- **Sort key:** `customer` (String) — the customer name

Each switchover/failover writes two entries (one per server) with:

| Field | Description |
| ----- | ----------- |
| `db_server_name` | Hostname of the Oracle server |
| `customer` | Customer name |
| `business_unit` | Business unit |
| `database_type` | Always `oracle` |
| `source_region` | Region the server was in before the operation |
| `target_region` | Region the server is now serving |
| `failover_status` | `success` or `failed` |
| `failback_status` | `success`, `failed`, or `pending` |
| `timestamp` | ISO 8601 UTC timestamp |

**Query examples:**

```bash
# Get all operations for a specific server
aws dynamodb query \
  --table-name "lab-dynamodb-oracle-dg-replication-dr-aps1" \
  --key-condition-expression "db_server_name = :host" \
  --expression-attribute-values '{":host":{"S":"oracle-primary-host"}}' \
  --region ap-south-1

# Scan all entries for a customer
aws dynamodb scan \
  --table-name "lab-dynamodb-oracle-dg-replication-dr-aps1" \
  --filter-expression "customer = :c" \
  --expression-attribute-values '{":c":{"S":"aaa"}}' \
  --region ap-south-1
```

## Naming Convention

All resources follow this pattern:

```text
<business_unit>-<resource_type>-oracle-dg-<purpose>-dr-<region_suffix>
```

| Component | Pattern | Example |
| --------- | ------- | ------- |
| Lambda | `<bu>-lambda-oracle-dg-<function>-dr-<rs>` | `lab-lambda-oracle-dg-prechecks-dr-aps1` |
| Step Functions | `<bu>-sfn-oracle-dg-<workflow>-dr-<rs>` | `lab-sfn-oracle-dg-switchover-dr-aps1` |
| DynamoDB | `<bu>-dynamodb-oracle-dg-<purpose>-dr-<rs>` | `lab-dynamodb-oracle-dg-replication-dr-aps1` |
| SNS | `<bu>-sns-dr-orchestration-status-notifications-<rs>` | `lab-sns-dr-orchestration-status-notifications-aps1` |
| Secrets Manager | `<bu>-secretsmanager-oracle-dg-<customer>-dr-<rs>` | `lab-secretsmanager-oracle-dg-aaa-dr-aps1` |
| IAM Role | `<bu>-iam-oracle-dg-<purpose>` | `lab-iam-oracle-dg-role` |
| CloudWatch Logs | `<bu>-logs-oracle-dg-<workflow>-dr-<rs>` | `lab-logs-oracle-dg-switchover-dr-aps1` |

Where:

- `<bu>` = business unit (from config, e.g. `lab`)
- `<rs>` = region suffix (`use1`, `use2`, `usw1`, `usw2`, `aps1`, `euw1`)
- The `*` in config YAML is replaced with the business unit at deploy time

## SNS Notifications

The solution sends formatted email notifications at each stage:

- **Pre-checks passed/failed** — detailed check results with PASS/FAIL per check
- **Switchover success/failure** — role change details, new primary/standby status
- **Failover success/failure** — RPO/RTO metrics, SCN data, estimated data loss

Notifications include:

- Server hostnames and private IPs (resolved from EC2 instance IDs)
- Customer name and business unit
- Context-specific next actions for the DBA team
- Retry status (if applicable)

## Networking

The stack creates a fully private VPC with no internet access:

- Isolated subnets (no NAT gateway, no internet gateway)
- VPC Endpoints for all required AWS services (SSM, SSM Messages, EC2, Secrets Manager, SNS, STS, CloudWatch Logs, DynamoDB)
- All traffic stays on the AWS backbone
- Lambda SG only allows outbound HTTPS (443) to endpoint SG
- Endpoint SG only allows inbound HTTPS (443) from Lambda SG

**Important:** The Lambda VPC is for Lambda-to-AWS-service communication only. The Lambdas do NOT connect directly to Oracle EC2 instances. They use SSM Run Command (via the SSM VPC Endpoint) to execute commands remotely on the Oracle instances.

## Project Structure

```text
oracle-datagaurd/
├── app.py                          # CDK app entry point
├── cdk.json                        # CDK configuration
├── config/
│   └── oracle-dg-automation.yaml   # Stack configuration
├── iam/
│   ├── hrp-internal-iam-oracle-dg-role/    # Unified Lambda role policies
│   ├── step-functions-switchover/          # Switchover SFN role policies
│   └── step-functions-failover/            # Failover SFN role policies
├── lambdas/
│   ├── hrp-internal-lambda-oracle-dg-prechecks-dr/     # Pre-checks
│   ├── hrp-internal-lambda-oracle-dg-switchover-dr/    # Switchover execution
│   ├── hrp-internal-lambda-oracle-dg-postchecks-dr/    # Post-checks
│   ├── hrp-internal-lambda-oracle-dg-failover-dr/      # Failover execution
│   ├── hrp-internal-lambda-oracle-dg-notification-dr/  # SNS notifications
│   └── hrp-internal-layer-oracle-dg-shared-helper-dr/  # Shared helper layer
├── stacks/
│   └── oracle_dg_automation_stack.py   # CDK stack definition
└── step-functions/
    ├── switchover/     # Switchover ASL definition
    └── failover/       # Failover ASL definition
```

## Troubleshooting

For detailed troubleshooting steps, see [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md).

**Quick diagnosis:**

| Symptom | Likely Cause | Fix |
| ------- | ------------ | --- |
| `ConnectTimeoutError` on SSM endpoint | Lambda and EC2 in different regions | Deploy stack in same region as EC2 |
| `AccessDenied` on `AssumeRole` | ExternalId in trust policy or wrong principal | Update trust policy (see TROUBLESHOOTING.md) |
| `No password found in ora_secrets` | Secret not populated | Populate secret (see Post-Deployment Setup) |
| Pre-checks `FAILED` | Oracle DG issue (flashback, lag, listener) | Check specific failed check output |
| `States.Timeout` after 900s | SSM Agent down or VPC endpoint issue | Restart SSM Agent, check SG rules |
| DynamoDB write timeout | Lambda SG blocking Gateway Endpoint | Verify SG allows outbound 443 to `0.0.0.0/0` |
| `AlreadyExists` on deploy | Resources from previous deployment | Delete IAM roles/secrets manually, then redeploy |
