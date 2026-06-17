# Security Policy

## Non-Production Disclaimer

This project is provided as sample code for educational and demonstration purposes. It is NOT intended for direct production deployment without additional security hardening. Review the production hardening recommendations below before deploying to production environments.

## Reporting a Vulnerability

If you discover a potential security issue in this project, we ask that you notify AWS/Amazon Security via our [vulnerability reporting page](http://aws.amazon.com/security/vulnerability-reporting/). Please do **not** create a public GitHub issue for security vulnerabilities.

## AWS Services Used

This solution uses the following AWS services:

| Service | Purpose |
| ------- | ------- |
| AWS Lambda | Execute Oracle Data Guard automation logic |
| AWS Step Functions | Orchestrate switchover/failover workflows |
| Amazon VPC | Network isolation for Lambda functions |
| AWS Systems Manager (SSM) | Execute commands on Oracle EC2 instances |
| AWS Secrets Manager | Store Oracle SYS credentials |
| Amazon DynamoDB | Audit trail for DR operations |
| Amazon SNS | Email notifications for DBA team |
| Amazon CloudWatch Logs | Lambda and Step Functions logging |

## Known Security Considerations

The following items are accepted as security debt for this sample code. They should be addressed before production deployment:

### SD1: DynamoDB Uses AWS-Owned Encryption

The DynamoDB table uses default AWS-owned encryption instead of a customer-managed KMS key (CMK). Data at rest is encrypted, but key management is not under customer control.

**Production fix:** Add `encryption=dynamodb.TableEncryption.CUSTOMER_MANAGED` with a dedicated KMS key.

### SD2: SNS Topic Not Encrypted with KMS

The SNS topic uses default encryption. Message content (hostnames, IPs, database status) is not encrypted with a CMK at rest.

**Production fix:** Add `master_key=kms.Alias.from_alias_name(self, "SnsKey", "alias/aws/sns")` to the topic.

### SD3: Lambda Environment Variables Not KMS-Encrypted

Lambda environment variables (`SNS_TOPIC_ARN`, `DR_ORCHESTRATION_TABLE`) are not encrypted with a custom KMS key. These variables contain resource ARNs only — no secrets.

**Production fix:** Add a KMS key and set `environment_encryption` on Lambda functions if required by compliance.

### SD4: Hardcoded Region Fallbacks

The helper module (`ssm_helper.py`) contains hardcoded region fallbacks (`us-east-1`, `us-east-2`) used only when environment variables are not set. In normal Lambda execution, `AWS_REGION` is always set by the runtime.

**Impact:** None during normal operation. Relevant only in local testing without env vars.

## Production Hardening Recommendations

Before deploying to production, implement the following:

### Encryption at Rest

- [ ] Enable KMS CMK encryption on DynamoDB table
- [ ] Enable KMS SSE on SNS topic
- [ ] Enable KMS encryption on CloudWatch Log Groups
- [ ] Consider KMS encryption for Lambda environment variables

### Monitoring and Auditing

- [ ] Enable VPC Flow Logs (to CloudWatch Logs or S3)
- [ ] Enable X-Ray tracing on Step Functions state machines
- [ ] Enable DynamoDB Point-in-Time Recovery
- [ ] Set up CloudWatch Alarms for Lambda errors and timeouts
- [ ] Enable AWS CloudTrail for API audit logging

### Access Control

- [ ] Enable SNS topic policy enforcing SSL (`aws:SecureTransport`)
- [ ] Consider restricting IAM wildcard resources to specific instance IDs if known at deploy time
- [ ] Implement secrets rotation strategy (manual rotation schedule with runbook)
- [ ] Review cross-account role trust policies before enabling cross-account access

### Network Security

- [ ] VPC is already fully isolated (no internet gateway, no NAT) — ✓
- [ ] All AWS API calls route through VPC Endpoints — ✓
- [ ] Security groups are least-privilege (443 only, SG-to-SG) — ✓

## Resource Cleanup

To remove all resources created by this solution:

```bash
# Destroy the CloudFormation stack
cdk destroy --force

# Manually delete retained resources (Secrets Manager, DynamoDB table)
aws secretsmanager delete-secret --secret-id <SECRET_NAME> --force-delete-without-recovery --region <REGION>
aws dynamodb delete-table --table-name <TABLE_NAME> --region <REGION>

# Delete IAM roles if redeploying to a different region
aws iam delete-role --role-name lab-iam-oracle-dg-role
aws iam delete-role --role-name lab-iam-oracle-dg-sfn-switchover-role
aws iam delete-role --role-name lab-iam-oracle-dg-sfn-failover-role
```

## Dependencies

| Package | Version | Purpose | License |
| ------- | ------- | ------- | ------- |
| aws-cdk-lib | >=2.170.0 | Infrastructure as Code | Apache-2.0 |
| constructs | >=10.0.0 | CDK constructs library | Apache-2.0 |
| pyyaml | >=6.0 | YAML configuration parsing | MIT |
| boto3 | >=1.26.0 | AWS SDK (Lambda runtime) | Apache-2.0 |
| cdk-nag | >=2.38.0 | Security and best practice checks | Apache-2.0 |
