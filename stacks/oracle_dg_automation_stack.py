"""
CDK Stack for Oracle Data Guard Automation.

Creates: VPC (isolated subnets, VPC endpoints), Per-function IAM roles (loaded from JSON),
         Lambda layer, Lambda functions, Switchover & Failover Step Functions state machines
         with CloudWatch logging, and a DynamoDB replication-status table per BU.
"""

import json
import os
from aws_cdk import (
    Stack,
    Duration,
    RemovalPolicy,
    CfnOutput,
    aws_iam as iam,
    aws_lambda as _lambda,
    aws_stepfunctions as sfn,
    aws_logs as logs,
    aws_secretsmanager as secretsmanager,
    aws_ec2 as ec2,
    aws_dynamodb as dynamodb,
    aws_sns as sns,
)
from constructs import Construct


class OracleDataGuardAutomationStack(Stack):

    def __init__(self, scope: Construct, construct_id: str,
                 config: dict, **kwargs):
        super().__init__(scope, construct_id, **kwargs)

        # ──────────────────────────────────────────
        # CONFIG VALUES
        # ──────────────────────────────────────────
        sc = config.get("stack_config", {})
        lambda_timeout = int(config["lambda_timeout_seconds"])
        lambda_memory = int(config["lambda_memory_mb"])

        base_dir = os.path.dirname(__file__)
        iam_dir = os.path.join(base_dir, "..", "iam")
        lambdas_dir = os.path.join(base_dir, "..", "lambdas")
        sfn_dir = os.path.join(base_dir, "..", "step-functions")

        # ──────────────────────────────────────────
        # VPC — Fully private, no NAT, no IGW
        # ──────────────────────────────────────────
        lambda_vpc = ec2.Vpc(
            self, "OracleDGVpc",
            vpc_name="oracle-dg-automation-vpc",
            max_azs=2,
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="Isolated",
                    subnet_type=ec2.SubnetType.PRIVATE_ISOLATED,
                    cidr_mask=24,
                ),
            ],
        )

        # ──────────────────────────────────────────
        # SECURITY GROUPS
        # ──────────────────────────────────────────
        # SG for VPC Endpoints — allows inbound 443 from Lambda SG
        endpoint_sg = ec2.SecurityGroup(
            self, "VpcEndpointSG",
            vpc=lambda_vpc,
            description="Security group for VPC Endpoints - allows HTTPS from Lambda SG",
            allow_all_outbound=False,
        )

        # SG for Lambda functions — allows outbound 443 to VPC Endpoints and DynamoDB
        lambda_sg = ec2.SecurityGroup(
            self, "LambdaSG",
            vpc=lambda_vpc,
            description="Security group for Oracle DG Lambda functions",
            allow_all_outbound=False,
        )

        # Lambda SG → Endpoint SG on port 443 (Interface Endpoints)
        lambda_sg.add_egress_rule(
            peer=endpoint_sg,
            connection=ec2.Port.tcp(443),
            description="Allow Lambda to reach Interface VPC Endpoints",
        )

        # Lambda SG → Any on port 443 for DynamoDB Gateway Endpoint
        # Gateway Endpoints route traffic via route tables (not SGs).
        # Since this VPC has no IGW/NAT, HTTPS to non-endpoint-SG destinations
        # can only reach the DynamoDB Gateway Endpoint prefix list.
        lambda_sg.add_egress_rule(
            peer=ec2.Peer.any_ipv4(),
            connection=ec2.Port.tcp(443),
            description="Allow Lambda to reach DynamoDB via Gateway Endpoint",
        )

        # Endpoint SG ← Lambda SG on port 443
        endpoint_sg.add_ingress_rule(
            peer=lambda_sg,
            connection=ec2.Port.tcp(443),
            description="Allow inbound HTTPS from Lambda SG",
        )

        # Subnet selection for Lambdas
        lambda_subnets = ec2.SubnetSelection(
            subnet_type=ec2.SubnetType.PRIVATE_ISOLATED,
        )

        # ──────────────────────────────────────────
        # VPC ENDPOINTS — All AWS services used by Lambdas
        # ──────────────────────────────────────────
        interface_endpoints = [
            ("SSM", ec2.InterfaceVpcEndpointAwsService.SSM),
            ("EC2", ec2.InterfaceVpcEndpointAwsService.EC2),
            ("SecretsManager", ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER),
            ("SNS", ec2.InterfaceVpcEndpointAwsService.SNS),
            ("STS", ec2.InterfaceVpcEndpointAwsService.STS),
            ("CloudWatchLogs", ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS),
            ("SSMMessages", ec2.InterfaceVpcEndpointAwsService.SSM_MESSAGES),
        ]

        for name, service in interface_endpoints:
            lambda_vpc.add_interface_endpoint(
                f"{name}Endpoint",
                service=service,
                private_dns_enabled=True,
                security_groups=[endpoint_sg],
                subnets=lambda_subnets,
            )

        # DynamoDB uses a Gateway endpoint (free, route-table based)
        lambda_vpc.add_gateway_endpoint(
            "DynamoDBEndpoint",
            service=ec2.GatewayVpcEndpointAwsService.DYNAMODB,
            subnets=[lambda_subnets],
        )

        # ──────────────────────────────────────────
        # DYNAMODB — replication status table
        # ──────────────────────────────────────────
        primary_bu = config.get("business_units", ["lab"])[0].lower()
        dr_table_name = config["db_replication_table_name"].replace("*", primary_bu)
        rs = {"us-east-1": "use1", "us-east-2": "use2", "us-west-1": "usw1",
              "us-west-2": "usw2", "ap-south-1": "aps1", "eu-west-1": "euw1"}.get(
              config["globals"]["region"], config["globals"]["region"].replace("-", ""))

        dr_table = dynamodb.Table(
            self, "DRReplicationTable",
            table_name=dr_table_name,
            partition_key=dynamodb.Attribute(
                name="db_server_name",
                type=dynamodb.AttributeType.STRING,
            ),
            sort_key=dynamodb.Attribute(
                name="customer",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ──────────────────────────────────────────
        # SNS TOPIC — DR orchestration notifications
        # ──────────────────────────────────────────
        sns_topic_name = config.get("sns_topic_name", "").replace("*", primary_bu)
        dr_sns_topic = sns.Topic(
            self, "DRNotificationTopic",
            topic_name=sns_topic_name,
            display_name="Oracle Data Guard DR Orchestration Notifications",
        )

        # ──────────────────────────────────────────
        # SECRETS MANAGER — one empty secret per customer
        # ──────────────────────────────────────────
        for customer in config.get("customers", []):
            name = customer["name"]
            secretsmanager.Secret(
                self, f"OracleDGSecret{name.upper()}",
                secret_name=f"{primary_bu}-secretsmanager-oracle-dg-{name}-dr-{rs}",
                description=f"Oracle DG config for customer {name.upper()} — populate values manually",
                removal_policy=RemovalPolicy.RETAIN,
            )

        # ──────────────────────────────────────────
        # HELPER: Load IAM policy JSON and substitute placeholders
        # ──────────────────────────────────────────
        def load_policy(folder, filename, substitutions=None):
            path = os.path.join(iam_dir, folder, filename)
            with open(path, "r") as f:
                policy_str = f.read()
            if substitutions:
                for key, value in substitutions.items():
                    policy_str = policy_str.replace(f"${{{key}}}", value)
            return json.loads(policy_str)

        def create_role(construct_id, role_name, iam_folder, substitutions=None, with_vpc=True):
            trust = load_policy(iam_folder, "trust-policy.json")
            resource = load_policy(iam_folder, "resource-policy.json", substitutions)

            principal_service = trust["Statement"][0]["Principal"]["Service"]
            is_lambda = principal_service == "lambda.amazonaws.com"

            managed = []
            if is_lambda:
                managed.append(iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"))
                if with_vpc:
                    managed.append(iam.ManagedPolicy.from_aws_managed_policy_name(
                        "service-role/AWSLambdaVPCAccessExecutionRole"))

            role = iam.Role(
                self, construct_id,
                role_name=role_name,
                assumed_by=iam.ServicePrincipal(principal_service),
                managed_policies=managed,
            )

            for stmt in resource["Statement"]:
                role.add_to_policy(iam.PolicyStatement(
                    sid=stmt.get("Sid", ""),
                    effect=iam.Effect.ALLOW if stmt.get("Effect", "Allow") == "Allow" else iam.Effect.DENY,
                    actions=stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]],
                    resources=stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]],
                ))

            return role

        # Common substitutions for policy placeholders
        policy_subs = {
            "AccountId": self.account,
            "Region": self.region,
            "SnsTopicName": sns_topic_name,
            "DROrchestrationTableName": dr_table_name,
            "PrechecksFunctionName": sc["prechecks_function_name"].replace("*", primary_bu),
            "SwitchoverFunctionName": sc["switchover_function_name"].replace("*", primary_bu),
            "PostchecksFunctionName": sc["postchecks_function_name"].replace("*", primary_bu),
            "FailoverFunctionName": sc["failover_function_name"].replace("*", primary_bu),
            "NotificationFunctionName": sc["notification_function_name"].replace("*", primary_bu),
        }

        # Replace * with business unit in all stack_config names
        for key in sc:
            if isinstance(sc[key], str) and '*' in sc[key]:
                sc[key] = sc[key].replace("*", primary_bu)

        # ──────────────────────────────────────────
        # IAM ROLE (unified for all Oracle DG lambdas)
        # ──────────────────────────────────────────
        unified_role = create_role(
            "UnifiedRole", sc["unified_role_name"],
            "oracle-dg-lambda-role", policy_subs)

        # ──────────────────────────────────────────
        # LAMBDA LAYER
        # ──────────────────────────────────────────
        shared_layer = _lambda.LayerVersion(
            self, "SharedHelperLayer",
            layer_version_name=f"{primary_bu}-layer-oracle-dg-shared-helper-dr",
            code=_lambda.Code.from_asset(
                os.path.join(lambdas_dir, "oracle-dg-shared-helper-layer")),
            compatible_runtimes=[_lambda.Runtime.PYTHON_3_12],
            description="Shared ssm_helper for Oracle DG automation",
        )

        # ──────────────────────────────────────────
        # LAMBDA FUNCTIONS
        # ──────────────────────────────────────────
        common_env = {
            "SNS_TOPIC_ARN": dr_sns_topic.topic_arn,
            "DR_ORCHESTRATION_TABLE": dr_table_name,
        }

        lambda_defs = [
            ("PrechecksFn", sc["prechecks_function_name"],
             "oracle-dg-prechecks-dr", "pre_checks.lambda_handler",
             unified_role, True),
            ("SwitchoverFn", sc["switchover_function_name"],
             "oracle-dg-switchover-dr", "switchover.lambda_handler",
             unified_role, True),
            ("PostchecksFn", sc["postchecks_function_name"],
             "oracle-dg-postchecks-dr", "post_checks.lambda_handler",
             unified_role, True),
            ("FailoverFn", sc["failover_function_name"],
             "oracle-dg-failover-dr", "failover.lambda_handler",
             unified_role, True),
            ("NotificationFn", sc["notification_function_name"],
             "oracle-dg-notification-dr", "notification.lambda_handler",
             unified_role, True),
        ]

        lambdas = {}
        for cid, fn_name, code_folder, handler, role, use_vpc in lambda_defs:
            fn = _lambda.Function(
                self, cid,
                function_name=fn_name,
                runtime=_lambda.Runtime.PYTHON_3_12,
                handler=handler,
                code=_lambda.Code.from_asset(os.path.join(lambdas_dir, code_folder)),
                role=role,
                layers=[shared_layer],
                timeout=Duration.seconds(lambda_timeout),
                memory_size=lambda_memory,
                environment=common_env,
                **({"vpc": lambda_vpc, "vpc_subnets": lambda_subnets, "security_groups": [lambda_sg]} if use_vpc else {}),
            )
            lambdas[fn_name] = fn

        # ──────────────────────────────────────────
        # STEP FUNCTIONS – SWITCHOVER WORKFLOW
        # ──────────────────────────────────────────
        sw_asl_path = os.path.join(
            sfn_dir, "switchover", "oracle-dg-switchover-dr.json")
        with open(sw_asl_path, "r") as f:
            sw_asl = f.read()

        for placeholder, value in {
            "${PreChecksLambdaArn}": lambdas[sc["prechecks_function_name"]].function_arn,
            "${SwitchoverLambdaArn}": lambdas[sc["switchover_function_name"]].function_arn,
            "${PostChecksLambdaArn}": lambdas[sc["postchecks_function_name"]].function_arn,
            "${NotificationLambdaArn}": lambdas[sc["notification_function_name"]].function_arn,
            "${DROrchestrationTable}": dr_table_name,
        }.items():
            sw_asl = sw_asl.replace(placeholder, value)

        sw_sfn_role = create_role(
            "SwitchoverSfnRole", sc["switchover_sfn_role_name"],
            "step-functions-switchover", policy_subs)

        sw_log_group = logs.LogGroup(
            self, "SwitchoverSfnLogGroup",
            log_group_name=sc["switchover_sfn_log_group_name"],
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.switchover_state_machine = sfn.CfnStateMachine(
            self, "SwitchoverStateMachine",
            state_machine_name=sc["switchover_state_machine_name"],
            definition_string=sw_asl,
            role_arn=sw_sfn_role.role_arn,
            state_machine_type="STANDARD",
            logging_configuration={
                "destinations": [{"cloudWatchLogsLogGroup": {"logGroupArn": sw_log_group.log_group_arn}}],
                "includeExecutionData": True,
                "level": "ALL",
            },
        )

        # ──────────────────────────────────────────
        # STEP FUNCTIONS – FAILOVER WORKFLOW
        # ──────────────────────────────────────────
        fo_asl_path = os.path.join(
            sfn_dir, "failover", "oracle-dg-failover-dr.json")
        with open(fo_asl_path, "r") as f:
            fo_asl = f.read()

        for placeholder, value in {
            "${FailoverPreChecksLambdaArn}": lambdas[sc["failover_function_name"]].function_arn,
            "${NotificationLambdaArn}": lambdas[sc["notification_function_name"]].function_arn,
            "${DROrchestrationTable}": dr_table_name,
        }.items():
            fo_asl = fo_asl.replace(placeholder, value)

        fo_sfn_role = create_role(
            "FailoverSfnRole", sc["failover_sfn_role_name"],
            "step-functions-failover", policy_subs)

        fo_log_group = logs.LogGroup(
            self, "FailoverSfnLogGroup",
            log_group_name=sc["failover_sfn_log_group_name"],
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.failover_state_machine = sfn.CfnStateMachine(
            self, "FailoverStateMachine",
            state_machine_name=sc["failover_state_machine_name"],
            definition_string=fo_asl,
            role_arn=fo_sfn_role.role_arn,
            state_machine_type="STANDARD",
            logging_configuration={
                "destinations": [{"cloudWatchLogsLogGroup": {"logGroupArn": fo_log_group.log_group_arn}}],
                "includeExecutionData": True,
                "level": "ALL",
            },
        )

        # ──────────────────────────────────────────
        # OUTPUTS
        # ──────────────────────────────────────────
        CfnOutput(self, "SwitchoverStateMachineArn",
                  value=self.switchover_state_machine.attr_arn)
        CfnOutput(self, "FailoverStateMachineArn",
                  value=self.failover_state_machine.attr_arn)
        CfnOutput(self, "DRReplicationTableName", value=dr_table_name)
        CfnOutput(self, "SNSTopicArn", value=dr_sns_topic.topic_arn)
        CfnOutput(self, "SharedLayerArn",
                  value=shared_layer.layer_version_arn)
        CfnOutput(self, "VpcId", value=lambda_vpc.vpc_id)
