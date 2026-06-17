"""
Switchover Lambda - Executes the DGMGRL switchover command and verifies the role change.
All DB/server details come from event['config'] at runtime.
"""
import json
from ssm_helper import extract_config, run_dgmgrl, run_sqlplus, publish_sns, put_dr_orchestration_entry


def lambda_handler(event, context):
    cfg = extract_config(event, context)
    execution_id = event.get('execution_id', 'unknown')
    print(f"[SWITCHOVER] Starting execution_id={execution_id}")
    print(f"[SWITCHOVER] Config: {json.dumps({k: v for k, v in cfg.items() if k != 'sys_password'}, indent=2)}")

    primary_inst = cfg['primary_server']
    standby_inst = cfg['standby_server']
    src_region = cfg['source_region']
    tgt_region = cfg['target_region']
    primary_db = cfg['primary_db_unique_name']
    standby_db = cfg['standby_db_unique_name']

    publish_sns(
        f'DataGuard Switchover STARTED - {execution_id}',
        f'Executing switchover to {standby_db}.\n'
        f'Primary: {primary_inst} ({src_region}) | Standby: {standby_inst} ({tgt_region})\n'
        f'Execution: {execution_id}'
    )

    # Execute switchover via DGMGRL with password auth (SYSDBA)
    result = run_dgmgrl(cfg, primary_inst, src_region,
        f'switchover to {standby_db};', connect_db=primary_db,
        comment='Execute switchover', timeout_seconds=480, use_password=True)

    stdout = result['stdout']
    switchover_ok = (
        'Switchover succeeded' in stdout
        or 'new primary' in stdout.lower()
        or ('New primary database' in stdout and 'is opening' in stdout)
    )

    if switchover_ok:
        # Verify new primary role and status
        new_primary_check = run_sqlplus(cfg, standby_inst, tgt_region,
            "SELECT DATABASE_ROLE, OPEN_MODE, SWITCHOVER_STATUS FROM V$DATABASE;",
            comment='Verify new primary role')

        # Verify old primary is now standby
        old_primary_check = run_sqlplus(cfg, primary_inst, src_region,
            "SELECT DATABASE_ROLE, OPEN_MODE, SWITCHOVER_STATUS FROM V$DATABASE;",
            comment='Verify old primary is now standby')

        # Check DG status via SQL
        config_check = run_sqlplus(cfg, standby_inst, tgt_region,
            "SELECT DB_UNIQUE_NAME, DATABASE_ROLE, OPEN_MODE FROM V$DATABASE;\n"
            "SELECT DEST_ID, STATUS, GAP_STATUS FROM V$ARCHIVE_DEST_STATUS WHERE DEST_ID<=2;",
            comment='Post-switchover config check')

        # Check MRP on new standby (old primary)
        mrp_check = run_sqlplus(cfg, primary_inst, src_region,
            "SELECT OPEN_MODE, DATABASE_ROLE FROM V$DATABASE;",
            comment='Check old primary is now standby with apply')

        if 'READ ONLY WITH APPLY' not in mrp_check['stdout'] and 'PHYSICAL STANDBY' in mrp_check['stdout']:
            run_sqlplus(cfg, primary_inst, src_region,
                "ALTER DATABASE OPEN READ ONLY;",
                comment='Open new standby read only')
            run_sqlplus(cfg, primary_inst, src_region,
                "ALTER DATABASE RECOVER MANAGED STANDBY DATABASE DISCONNECT FROM SESSION;",
                comment='Start MRP on new standby')

        # Write DynamoDB entry
        try:
            put_dr_orchestration_entry(cfg, 'switchover', 'SUCCESS', {
                'new_primary': standby_db,
                'new_standby': primary_db,
                'execution_id': execution_id,
            })
        except Exception as e:
            print(f"DynamoDB write failed: {e}")

        return {
            'status': 'SUCCESS',
            'message': f'Switchover to {standby_db} succeeded',
            'configuration': config_check['stdout'][:500],
            'old_primary_status': old_primary_check['stdout'][:300],
            'new_primary_status': new_primary_check['stdout'][:300],
            'mrp_status': mrp_check['stdout'][:200],
        }
    else:
        try:
            put_dr_orchestration_entry(cfg, 'switchover', 'failed', {
                'new_primary': primary_db,
                'new_standby': standby_db,
                'execution_id': execution_id,
            })
        except Exception as e:
            print(f"DynamoDB write failed: {e}")
        return {
            'status': 'FAILED',
            'message': 'Switchover command did not succeed',
            'stdout': result['stdout'][:2000],
            'stderr': result['stderr'][:1000],
        }
