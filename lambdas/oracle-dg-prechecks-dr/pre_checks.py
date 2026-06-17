"""
Pre-checks Lambda - Implements all 10 pre-check steps from the runbook.
All DB/server details come from event['config'] at runtime.
"""
 
import json
from ssm_helper import extract_config, run_sqlplus, run_dgmgrl, run_command_on_instance, get_sid_for_instance


def lambda_handler(event, context):
    cfg = extract_config(event, context)
    operation = event.get('operation', 'switchover_prechecks')
    print(f"[PRE-CHECKS] Starting operation={operation}")
    print(f"[PRE-CHECKS] Config: {json.dumps({k: v for k, v in cfg.items() if k != 'sys_password'}, indent=2)}")

    primary_inst = cfg['primary_server']
    standby_inst = cfg['standby_server']
    src_region = cfg['source_region']
    tgt_region = cfg['target_region']
    primary_db = cfg['primary_db_unique_name']
    standby_db = cfg['standby_db_unique_name']

    results = {}
    all_passed = True

    # 1. Transport Lag and Apply Lag Check (DGMGRL)
    lag_check = run_dgmgrl(cfg, primary_inst, src_region,
        f'show database {standby_db};',
        connect_db=primary_db, comment='Check transport/apply lag')
    lag_ok = ('Transport Lag:      0 seconds' in lag_check['stdout']
              and 'Apply Lag:          0 seconds' in lag_check['stdout'])
    results['1_transport_apply_lag'] = {'passed': lag_ok, 'output': lag_check['stdout'][:500]}
    if not lag_ok: all_passed = False

    # 2. Protection Mode Verification
    prot_check = run_sqlplus(cfg, primary_inst, src_region,
        "SELECT PROTECTION_MODE, PROTECTION_LEVEL FROM V$DATABASE;",
        comment='Protection mode check')
    prot_ok = ('MAXIMUM AVAILABILITY' in prot_check['stdout'].upper()
               or 'MAXIMUM PERFORMANCE' in prot_check['stdout'].upper())
    results['2_protection_mode'] = {'passed': prot_ok, 'output': prot_check['stdout'][:300]}
    if not prot_ok: all_passed = False

    # 3. Active Sessions / Blocking Locks on Primary
    sessions_check = run_sqlplus(cfg, primary_inst, src_region,
        "SELECT COUNT(*) AS ACTIVE_SESSIONS FROM V$SESSION WHERE STATUS = 'ACTIVE' AND TYPE = 'USER';\n"
        "SELECT COUNT(*) AS BLOCKING_LOCKS FROM V$LOCK WHERE BLOCK = 1;",
        comment='Active sessions and blocking locks')
    results['3_active_sessions'] = {'passed': True, 'output': sessions_check['stdout'][:300]}

    # 4. Static Listener Configuration
    listener_primary = run_command_on_instance(
        primary_inst, src_region,
        ["sudo su - oracle -c 'cat $ORACLE_HOME/network/admin/listener.ora | grep -A5 _DGMGRL'"],
        oracle_home=cfg['oracle_home'], oracle_sid=get_sid_for_instance(cfg, primary_inst),
        comment='Listener check primary', cfg=cfg)
    listener_standby = run_command_on_instance(
        standby_inst, tgt_region,
        ["sudo su - oracle -c 'cat $ORACLE_HOME/network/admin/listener.ora | grep -A5 _DGMGRL'"],
        oracle_home=cfg['oracle_home'], oracle_sid=get_sid_for_instance(cfg, standby_inst),
        comment='Listener check standby', cfg=cfg)
    listener_ok = ('DGMGRL' in listener_primary['stdout'] and 'DGMGRL' in listener_standby['stdout'])
    results['4_static_listener'] = {
        'passed': listener_ok,
        'output': f"Primary: {listener_primary['stdout'][:200]}\nStandby: {listener_standby['stdout'][:200]}",
    }
    if not listener_ok: all_passed = False

    # 5. Flashback Retention & FRA Space
    fra_check = run_sqlplus(cfg, primary_inst, src_region,
        "SELECT NAME, SPACE_LIMIT/1024/1024/1024 AS LIMIT_GB, "
        "SPACE_USED/1024/1024/1024 AS USED_GB, "
        "SPACE_RECLAIMABLE/1024/1024/1024 AS RECLAIMABLE_GB "
        "FROM V$RECOVERY_FILE_DEST;",
        comment='FRA space check')
    results['5_fra_space'] = {'passed': True, 'output': fra_check['stdout'][:300]}

    # 6. Flashback Status (Mandatory)
    fb_primary = run_sqlplus(cfg, primary_inst, src_region,
        "SELECT FLASHBACK_ON FROM V$DATABASE;", comment='Flashback status primary')
    fb_standby = run_sqlplus(cfg, standby_inst, tgt_region,
        "SELECT FLASHBACK_ON FROM V$DATABASE;", comment='Flashback status standby')
    fb_ok = 'YES' in fb_primary['stdout'] and 'YES' in fb_standby['stdout']
    results['6_flashback_status'] = {
        'passed': fb_ok,
        'output': f"Primary: {fb_primary['stdout'][:100]}\nStandby: {fb_standby['stdout'][:100]}",
    }
    if not fb_ok: all_passed = False

    # 7. Standby Database Status
    stdby_status = run_sqlplus(cfg, standby_inst, tgt_region,
        "SELECT OPEN_MODE, DATABASE_ROLE, FLASHBACK_ON FROM V$DATABASE;",
        comment='Standby DB status')
    stdby_ok = ('READ ONLY WITH APPLY' in stdby_status['stdout']
                and 'PHYSICAL STANDBY' in stdby_status['stdout'])
    results['7_standby_status'] = {'passed': stdby_ok, 'output': stdby_status['stdout'][:300]}
    if not stdby_ok: all_passed = False

    # 8. PDB Status (CDB)
    pdb_check = run_sqlplus(cfg, standby_inst, tgt_region,
        "SHOW PDBS;", comment='PDB status check')
    results['8_pdb_status'] = {'passed': True, 'output': pdb_check['stdout'][:300]}

    # 9. Archive Log Gap (Must be ZERO)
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
    gap_check = run_sqlplus(cfg, standby_inst, tgt_region, gap_sql, comment='Archive log gap check')
    gap_ok = True
    for line in gap_check['stdout'].split('\n'):
        stripped = line.strip()
        if stripped and stripped[0].isdigit():
            parts = stripped.split()
            if len(parts) >= 3:
                try:
                    if int(parts[2]) != 0: gap_ok = False
                except ValueError:
                    pass
    results['9_archive_log_gap'] = {'passed': gap_ok, 'output': gap_check['stdout'][:400]}
    if not gap_ok: all_passed = False

    # 10. db_unique_name and db_name Parameters
    dbname_primary = run_sqlplus(cfg, primary_inst, src_region,
        "SHOW PARAMETER db_unique_name;\nSHOW PARAMETER db_name;", comment='DB name params primary')
    dbname_standby = run_sqlplus(cfg, standby_inst, tgt_region,
        "SHOW PARAMETER db_unique_name;\nSHOW PARAMETER db_name;", comment='DB name params standby')
    results['10_db_names'] = {
        'passed': True,
        'output': f"Primary: {dbname_primary['stdout'][:200]}\nStandby: {dbname_standby['stdout'][:200]}",
    }

    # Additional: DGMGRL Configuration & Validate (Switchover steps 2 & 3)
    if operation == 'switchover_prechecks':
        config_check = run_dgmgrl(cfg, primary_inst, src_region,
            'show configuration;', connect_db=primary_db, comment='DG configuration status')
        config_ok = 'SUCCESS' in config_check['stdout']
        results['dg_configuration'] = {'passed': config_ok, 'output': config_check['stdout'][:500]}
        if not config_ok: all_passed = False

        validate_primary = run_dgmgrl(cfg, primary_inst, src_region,
            f'VALIDATE DATABASE {primary_db};', connect_db=primary_db,
            comment='Validate primary for switchover')
        primary_ready = 'Ready for Switchover:  Yes' in validate_primary['stdout']
        results['validate_primary'] = {'passed': primary_ready, 'output': validate_primary['stdout'][:500]}
        if not primary_ready: all_passed = False

        validate_standby = run_dgmgrl(cfg, primary_inst, src_region,
            f'VALIDATE DATABASE {standby_db};', connect_db=primary_db,
            comment='Validate standby for switchover')
        standby_ready = 'Ready for Switchover:  Yes' in validate_standby['stdout']
        results['validate_standby'] = {'passed': standby_ready, 'output': validate_standby['stdout'][:500]}
        if not standby_ready: all_passed = False

    elif operation == 'failover_prechecks':
        validate_standby = run_dgmgrl(cfg, standby_inst, tgt_region,
            f'VALIDATE DATABASE {standby_db};', connect_db=standby_db,
            comment='Validate standby for failover')
        failover_ready = 'Ready for Failover:    Yes' in validate_standby['stdout']
        results['validate_standby_failover'] = {
            'passed': failover_ready, 'output': validate_standby['stdout'][:500]}
        if not failover_ready: all_passed = False

        scn_check = run_sqlplus(cfg, standby_inst, tgt_region,
            "ALTER SESSION SET NLS_DATE_FORMAT='DD-MON-YY HH24:MI:SS';\n"
            "SELECT SCN_TO_TIMESTAMP(current_scn) FROM V$DATABASE;",
            comment='SCN timestamp for RPO')
        results['scn_timestamp'] = {'passed': True, 'output': scn_check['stdout'][:300]}

    response = {
        'status': 'PASSED' if all_passed else 'FAILED',
        'operation': operation,
        'checks': results,
        'summary': f"{'All' if all_passed else 'Some'} pre-checks {'passed' if all_passed else 'FAILED'}",
        'resolved_config': {
            'primary_hostname': cfg.get('primary_hostname', ''),
            'primary_ip': cfg.get('primary_ip', ''),
            'standby_hostname': cfg.get('standby_hostname', ''),
            'standby_ip': cfg.get('standby_ip', ''),
        },
    }
    print(f"[PRE-CHECKS] Result: {json.dumps(response, indent=2, default=str)}")
    return response
