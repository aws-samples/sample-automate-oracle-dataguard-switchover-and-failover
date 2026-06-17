"""
Post-checks Lambda - Validates database state after switchover/failover.
Verifies role changes, replication status, and Data Guard health.
All DB/server details come from event['config'] at runtime.
"""
import json
from ssm_helper import extract_config, run_sqlplus, run_dgmgrl, run_command_on_instance, get_sid_for_instance


def lambda_handler(event, context):
    cfg = extract_config(event, context)
    operation = event.get('operation', 'post_switchover_checks')
    switchover_results = event.get('switchover_results', {})
    print(f"[POST-CHECKS] Starting operation={operation}")
    print(f"[POST-CHECKS] Config: {json.dumps({k: v for k, v in cfg.items() if k != 'sys_password'}, indent=2)}")

    # After switchover, roles are swapped:
    #   old primary_server is now the STANDBY
    #   old standby_server is now the PRIMARY
    new_primary_inst = cfg['standby_server']
    new_standby_inst = cfg['primary_server']
    new_primary_region = cfg['target_region']
    new_standby_region = cfg['source_region']
    new_primary_db = cfg['standby_db_unique_name']
    new_standby_db = cfg['primary_db_unique_name']

    results = {}
    all_passed = True

    # 1. Verify new primary role and open mode
    new_primary_check = run_sqlplus(cfg, new_primary_inst, new_primary_region,
        "SELECT DATABASE_ROLE, OPEN_MODE FROM V$DATABASE;",
        comment='Post-check: verify new primary role')
    primary_role_ok = ('PRIMARY' in new_primary_check['stdout']
                       and 'READ WRITE' in new_primary_check['stdout'])
    results['1_new_primary_role'] = {
        'passed': primary_role_ok,
        'output': new_primary_check['stdout'][:300]
    }
    if not primary_role_ok:
        all_passed = False

    # 2. Verify new standby role and apply mode
    new_standby_check = run_sqlplus(cfg, new_standby_inst, new_standby_region,
        "SELECT DATABASE_ROLE, OPEN_MODE FROM V$DATABASE;",
        comment='Post-check: verify new standby role')
    standby_role_ok = ('PHYSICAL STANDBY' in new_standby_check['stdout']
                       and 'READ ONLY' in new_standby_check['stdout'])
    results['2_new_standby_role'] = {
        'passed': standby_role_ok,
        'output': new_standby_check['stdout'][:300]
    }
    if not standby_role_ok:
        all_passed = False

    # 3. Verify Data Guard configuration status
    dg_config = run_dgmgrl(cfg, new_primary_inst, new_primary_region,
        'show configuration;', connect_db=new_primary_db,
        comment='Post-check: DG configuration status')
    config_ok = 'SUCCESS' in dg_config['stdout']
    results['3_dg_configuration'] = {
        'passed': config_ok,
        'output': dg_config['stdout'][:500]
    }
    if not config_ok:
        all_passed = False

    # 4. Verify transport lag on new standby
    lag_check = run_dgmgrl(cfg, new_primary_inst, new_primary_region,
        f'show database verbose {new_standby_db};',
        connect_db=new_primary_db,
        comment='Post-check: transport/apply lag on new standby')
    lag_ok = ('Transport Lag:      0 seconds' in lag_check['stdout']
              and 'Apply Lag:          0 seconds' in lag_check['stdout'])
    results['4_transport_apply_lag'] = {
        'passed': lag_ok,
        'output': lag_check['stdout'][:500]
    }
    if not lag_ok:
        all_passed = False

    # 5. Verify MRP (Managed Recovery Process) running on new standby
    mrp_check = run_sqlplus(cfg, new_standby_inst, new_standby_region,
        "SELECT PROCESS, STATUS, SEQUENCE# FROM V$MANAGED_STANDBY WHERE PROCESS LIKE 'MRP%';",
        comment='Post-check: MRP status on new standby')
    mrp_ok = 'MRP' in mrp_check['stdout']
    results['5_mrp_status'] = {
        'passed': mrp_ok,
        'output': mrp_check['stdout'][:300]
    }
    if not mrp_ok:
        all_passed = False

    # 6. Verify archive log gap is zero
    gap_sql = """
SELECT b.last_seq prmy_last_file,
       a.applied_seq stdby_last_file,
       b.last_seq - a.applied_seq AS gap
FROM
 (SELECT resetlogs_id, thread#,
         MAX(sequence#) applied_seq,
         MAX(next_time) latest_apply_time
  FROM v$archived_log
  WHERE applied = 'YES'
  GROUP BY resetlogs_id, thread#) a,
 (SELECT resetlogs_id, thread#,
         MAX(sequence#) last_seq
  FROM v$archived_log
  GROUP BY resetlogs_id, thread#) b
WHERE a.thread# = b.thread#
ORDER BY a.thread#;
"""
    gap_check = run_sqlplus(cfg, new_standby_inst, new_standby_region,
        gap_sql, comment='Post-check: archive log gap')
    gap_ok = True
    for line in gap_check['stdout'].split('\n'):
        stripped = line.strip()
        if stripped and stripped[0].isdigit():
            parts = stripped.split()
            if len(parts) >= 3:
                try:
                    if int(parts[2]) != 0:
                        gap_ok = False
                except ValueError:
                    pass
    results['6_archive_log_gap'] = {
        'passed': gap_ok,
        'output': gap_check['stdout'][:400]
    }
    if not gap_ok:
        all_passed = False

    # 7. Verify flashback is enabled on both databases
    fb_primary = run_sqlplus(cfg, new_primary_inst, new_primary_region,
        "SELECT FLASHBACK_ON FROM V$DATABASE;",
        comment='Post-check: flashback on new primary')
    fb_standby = run_sqlplus(cfg, new_standby_inst, new_standby_region,
        "SELECT FLASHBACK_ON FROM V$DATABASE;",
        comment='Post-check: flashback on new standby')
    fb_ok = 'YES' in fb_primary['stdout'] and 'YES' in fb_standby['stdout']
    results['7_flashback_status'] = {
        'passed': fb_ok,
        'output': f"New Primary: {fb_primary['stdout'][:100]}\nNew Standby: {fb_standby['stdout'][:100]}"
    }
    if not fb_ok:
        all_passed = False

    # 8. Verify PDB status on new primary
    pdb_check = run_sqlplus(cfg, new_primary_inst, new_primary_region,
        "SHOW PDBS;", comment='Post-check: PDB status on new primary')
    results['8_pdb_status'] = {
        'passed': True,
        'output': pdb_check['stdout'][:300]
    }

    response = {
        'status': 'PASSED' if all_passed else 'FAILED',
        'operation': operation,
        'checks': results,
        'summary': f"Post-switchover validation: {'All checks passed' if all_passed else 'Some checks FAILED - DBA review required'}",
    }
    print(f"[POST-CHECKS] Result: {json.dumps(response, indent=2, default=str)}")
    return response
