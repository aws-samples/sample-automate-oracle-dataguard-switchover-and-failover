#!/usr/bin/env python3
"""Standalone CDK app for deploying the Oracle DG orchestration stack to a lab account."""

import os
import yaml
import aws_cdk as cdk
from stacks.oracle_dg_automation_stack import OracleDataGuardAutomationStack

app = cdk.App()

config_path = os.path.join(os.path.dirname(__file__), "config", "oracle-dg-automation.yaml")
with open(config_path) as f:
    config = yaml.safe_load(f)

OracleDataGuardAutomationStack(
    app, config["globals"]["stack_name"],
    config=config,
    env=cdk.Environment(
        account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=config["globals"]["region"],
    ),
)

app.synth()
