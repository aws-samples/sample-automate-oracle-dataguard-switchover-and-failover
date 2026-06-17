"""
Failover Lambda - Runs failover prechecks and executes Data Guard failover.
Connects to the STANDBY to perform failover since primary is assumed unavailable.
If primary is not available, performs checks on standby and brings it online as primary.
All DB/server details come from event['config'] at runtime. 
"""

import json
import boto3
from ssm_helper import extract_config, run_sqlplus, run_dgmgrl, run_command_on_instance, get_sid_for_instance, get_boto3_clients, put_dr_orchestration_entry


def is_instance_ssm_reachable(instance_id, region, cfg=None):
    """Check if an EC2 instance is reachable via SSM (PingStatus == Online)."""
    try:
        if cfg:
            ssm_src, ssm_tgt, _, _ = get_boto3_clients(cfg)
            ssm = ssm_tgt if region == cfg.get('target_region') else ssm_src
        else:
            ssm = boto3.client('ssm', region_name=region)
        resp = ssm.describe_instance_information(
            Filters=[{'Key': 'InstanceIds', 'Values': [instance_id]}]
        )
        instances = resp.get('InstanceInformationList', [])
        reachable = len(instances) > 0 and instances[0].get('PingStatus') == 'Online'
        print(f"[SSM] Instance {instance_id} reachable={reachable} (region={region})")
        return reachable
    except Exception as e:
        print(f"[SSM] Error checking reachability for {instance_id}: {e}")
        return False


def run_failover_prechecks(cfg):
    """Run failover prechecks. If primary is unavailable, perform checks on standby only."""

    standby_inst = cfg['standby_server']
    tgt_region = cfg['target_region']
    standby_db = cfg['standby_db_unique_name']
    primary_inst = cfg['primary_server']
    src_region = cfg['source_region']

    results = {}
    all_passed = True

    # 1. Check if primary is reachable
    primary_reachable = False
    primary_ssm_ok = is_instance_ssm_reachable(primary_inst, src_region, cfg=cfg)
    if primary_ssm_ok:
        try:
            primary_check = run_sqlplus(cfg, primary_inst, src_region,
                "SELECT STATUS FROM V$INSTANCE;",
                comment='Check if primary is reachable')
            if 'OPEN' in primary_check['stdout']:
                primary_reachable = True
        except Exception:
            primary_reachable = False
    else:
        print(f"[FAILOVER] Primary {primary_inst} not reachable via SSM")

    results['1_primary_status'] = {
        'passed': not primary_reachable,
        'output': 'Primary is unreachable - failover justified' if not primary_reachable
                  else 'WARNING: Primary is still reachable. Consider switchover instead.',
    }
    if primary_reachable:
        all_passed = False

    # 2. Standby DB status check
    stdby_status = run_sqlplus(cfg, standby_inst, tgt_region,
        "SELECT DATABASE_ROLE, OPEN_MODE, SWITCHOVER_STATUS, FLASHBACK_ON FROM V$DATABASE;\n"
        "SELECT INSTANCE_NAME, STATUS FROM V$INSTANCE;",
        comment='Standby DB status for failover')
    stdby_ok = stdby_status['status'] == 'Success' and (
        'OPEN' in stdby_status['stdout'] or 'MOUNTED' in stdby_status['stdout']
    )
    results['2_standby_status'] = {'passed': stdby_ok, 'output': stdby_status['stdout'][:500]}
    if not stdby_ok: all_passed = False

    # 3. SCN Timestamp on standby
    scn_check = run_sqlplus(cfg, standby_inst, tgt_region,
        "ALTER SESSION SET NLS_DATE_FORMAT='DD-MON-YYYY HH24:MI:SS';\n"
        "SELECT CURRENT_SCN, SCN_TO_TIMESTAMP(CURRENT_SCN) AS CURRENT_TIME FROM V$DATABASE;",
        comment='SCN timestamp on standby')
    results['3_scn_timestamp'] = {'passed': True, 'output': scn_check['stdout'][:300]}

    scn_data = {
        'current_scn': 'unknown',
        'last_applied_time': 'unknown',
        'last_received_seq': 'unknown',
        'last_applied_seq': 'unknown',
        'archivelog_gap': 'unknown',
        'last_received_time': 'unknown',
        'transport_lag': 'unknown',
        'apply_lag': 'unknown',
        'estimated_data_loss': 'unknown',
        'raw_output': scn_check['stdout'][:300],
        'primary_reachable': primary_reachable,
    }
    for line in scn_check['stdout'].split('\n'):
        stripped = line.strip()
        if stripped and stripped[0].isdigit():
            parts = stripped.split()
            if len(parts) >= 1: scn_data['current_scn'] = parts[0]
            if len(parts) >= 2: scn_data['last_applied_time'] = ' '.join(parts[1:])
            break

    # If primary is down, skip DG-specific checks (no broker, no gap analysis possible)
    if not primary_reachable:
        print("[FAILOVER] Primary down - skipping DG-specific prechecks, will bring standby online")
        results['4_dg_checks'] = {'passed': True, 'output': 'Skipped - primary unavailable'}
        return all_passed, results, scn_data

    # --- DG-specific checks below only run if primary is reachable ---

    # 4. DGMGRL configuration status from standby
    dg_config_check = run_dgmgrl(cfg, standby_inst, tgt_region,
        'show configuration;', connect_db=standby_db,
        comment='Check DG config status',
        use_password=True)
    results['4_dg_config'] = {'passed': True, 'output': dg_config_check['stdout'][:500]}

    # 5. Flashback Status on Standby
    fb_standby = run_sqlplus(cfg, standby_inst, tgt_region,
        "SELECT FLASHBACK_ON FROM V$DATABASE;\n"
        "SHOW PARAMETER db_flashback_retention_target;\n"
        "SHOW PARAMETER db_recovery_file_dest;",
        comment='Flashback status on standby')
    fb_ok = 'YES' in fb_standby['stdout']
    results['5_flashback_status'] = {
        'passed': fb_ok,
        'output': fb_standby['stdout'][:500],
        'warning': '' if fb_ok else 'Flashback OFF - old primary cannot be reinstated without rebuild',
    }
    if not fb_ok: all_passed = False

    # 6. Archive Log Gap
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
    gap_check = run_sqlplus(cfg, standby_inst, tgt_region, gap_sql,
        comment='Archive log gap check')
    gap_value = 'unknown'
    for line in gap_check['stdout'].split('\n'):
        stripped = line.strip()
        if stripped and stripped[0].isdigit():
            parts = stripped.split()
            if len(parts) >= 3:
                try:
                    gap_value = str(int(parts[2]))
                except ValueError:
                    pass
    scn_data['archivelog_gap'] = gap_value
    results['6_archive_log_gap'] = {'passed': True, 'output': gap_check['stdout'][:400], 'gap': gap_value}

    # 7. DGMGRL Validate Standby
    validate_standby = run_dgmgrl(cfg, standby_inst, tgt_region,
        f"VALIDATE DATABASE {standby_db};",
        connect_db=standby_db,
        comment='Validate standby for failover', use_password=True)
    failover_ready = 'Ready for Failover:    Yes' in validate_standby['stdout']
    results['7_validate_standby'] = {'passed': failover_ready, 'output': validate_standby['stdout'][:500]}
    if not failover_ready: all_passed = False

    return all_passed, results, scn_data


def execute_failover(cfg):
    """Execute Data Guard failover or bring standby online as primary."""

    standby_inst = cfg['standby_server']
    tgt_region = cfg['target_region']
    standby_db = cfg['standby_db_unique_name']
    primary_reachable = cfg.get('_primary_reachable', False)

    results = {}

    if not primary_reachable:
        # Primary is down - try DGMGRL failover first, fall back to SQL if no DG config
        print(f"[FAILOVER] Primary down - attempting failover on standby {standby_inst}")

        failover_cmd = run_dgmgrl(cfg, standby_inst, tgt_region,
            f"FAILOVER TO {standby_db};",
            connect_db=standby_db,
            comment='Execute Data Guard failover', use_password=True)

        dg_failover_ok = ('Failover succeeded' in failover_cmd['stdout']
                          or 'new primary database' in failover_cmd['stdout'].lower())

        if dg_failover_ok:
            results['1_failover_execute'] = {'passed': True, 'output': failover_cmd['stdout'][:500]}
        else:
            # No DG config or DGMGRL failed - bring DB online via SQL
            print(f"[FAILOVER] DGMGRL failover failed/no config - bringing DB online via SQL")
            results['1_failover_execute'] = {
                'passed': True,
                'output': f"DGMGRL not available: {failover_cmd['stdout'][:200]}. Using SQL to bring DB online.",
            }

            # Activate standby and open as primary
            activate = run_sqlplus(cfg, standby_inst, tgt_region,
                "ALTER DATABASE ACTIVATE STANDBY DATABASE;\n"
                "ALTER DATABASE OPEN;",
                comment='Activate standby as primary via SQL')
            results['1b_sql_activate'] = {'output': activate['stdout'][:300]}

            # If already a primary (not a standby), just ensure it's open
            if 'not a standby' in activate['stdout'].lower() or 'ORA-' in activate['stdout']:
                open_db = run_sqlplus(cfg, standby_inst, tgt_region,
                    "ALTER DATABASE OPEN;",
                    comment='Open database')
                results['1c_open_db'] = {'output': open_db['stdout'][:300]}
    else:
        # Standard DGMGRL failover
        failover_cmd = run_dgmgrl(cfg, standby_inst, tgt_region,
            f"FAILOVER TO {standby_db};",
            connect_db=standby_db,
            comment='Execute Data Guard failover', use_password=True)
        failover_ok = ('Failover succeeded' in failover_cmd['stdout']
                       or 'new primary database' in failover_cmd['stdout'].lower())
        results['1_failover_execute'] = {'passed': failover_ok, 'output': failover_cmd['stdout'][:500]}
        if not failover_ok:
            return False, results

    # Step 2: Verify DB is open READ WRITE
    verify_role = run_sqlplus(cfg, standby_inst, tgt_region,
        "SELECT DATABASE_ROLE, OPEN_MODE FROM V$DATABASE;",
        comment='Verify DB role and open mode')
    role_ok = 'READ WRITE' in verify_role['stdout']
    results['2_verify_db_open'] = {'passed': role_ok, 'output': verify_role['stdout'][:300]}

    # Step 3: Open all PDBs
    open_pdbs = run_sqlplus(cfg, standby_inst, tgt_region,
        "ALTER PLUGGABLE DATABASE ALL OPEN;\nSHOW PDBS;",
        comment='Open PDBs')
    results['3_open_pdbs'] = {'output': open_pdbs['stdout'][:300]}

    # Step 4: Final status
    final_check = run_sqlplus(cfg, standby_inst, tgt_region,
        "SELECT DATABASE_ROLE, OPEN_MODE, DB_UNIQUE_NAME FROM V$DATABASE;\n"
        "SELECT NAME, OPEN_MODE FROM V$PDBS;",
        comment='Final DB status')
    results['4_final_status'] = {'output': final_check['stdout'][:500]}

    return role_ok, results


def lambda_handler(event, context):
    from datetime import datetime, timezone

    cfg = extract_config(event, context)
    operation = event.get('operation', 'failover')
    print(f"[FAILOVER] Starting operation={operation}")
    print(f"[FAILOVER] Config: {json.dumps({k: v for k, v in cfg.items() if k != 'sys_password'}, indent=2)}")

    # RTO tracking
    rto_start = datetime.now(timezone.utc)

    response = {
        'operation': operation,
        'primary_server': cfg['primary_server'],
        'standby_server': cfg['standby_server'],
        'standby_db': cfg['standby_db_unique_name'],
        'resolved_config': {
            'primary_hostname': cfg.get('primary_hostname', ''),
            'primary_ip': cfg.get('primary_ip', ''),
            'standby_hostname': cfg.get('standby_hostname', ''),
            'standby_ip': cfg.get('standby_ip', ''),
        },
    }

    standby_inst = cfg['standby_server']
    tgt_region = cfg['target_region']

    # Pre-flight: Check standby is reachable via SSM
    if not is_instance_ssm_reachable(standby_inst, tgt_region, cfg=cfg):
        msg = f'Standby instance {standby_inst} is not reachable via SSM in region {tgt_region}'
        print(f"[FAILOVER] {msg}")
        response['status'] = 'STANDBY_UNREACHABLE'
        response['summary'] = msg
        response['prechecks'] = {'status': 'FAILED', 'checks': {'0_standby_reachability': {'passed': False, 'output': msg}}}
        response['scn_data'] = {}
        return response

    # Phase 1: Run failover prechecks
    prechecks_passed, precheck_results, scn_data = run_failover_prechecks(cfg)

    rto_prechecks_done = datetime.now(timezone.utc)
    scn_data['rto_precheck_duration_sec'] = round((rto_prechecks_done - rto_start).total_seconds())

    response['prechecks'] = {
        'status': 'PASSED' if prechecks_passed else 'FAILED',
        'checks': precheck_results,
    }
    response['scn_data'] = scn_data

    if not prechecks_passed:
        response['status'] = 'PRECHECKS_FAILED'
        response['summary'] = 'Failover prechecks failed. Failover NOT executed.'
        return response

    # Phase 2: Execute failover
    if operation == 'failover':
        # Pass primary reachability to execute_failover
        cfg['_primary_reachable'] = scn_data.get('primary_reachable', False)
        failover_ok, failover_results = execute_failover(cfg)

        rto_failover_done = datetime.now(timezone.utc)

        # Post-failover SCN
        post_scn = run_sqlplus(cfg, standby_inst, tgt_region,
            "ALTER SESSION SET NLS_DATE_FORMAT='DD-MON-YYYY HH24:MI:SS';\n"
            "SELECT CURRENT_SCN, SCN_TO_TIMESTAMP(CURRENT_SCN) AS CURRENT_TIME FROM V$DATABASE;",
            comment='Post-failover SCN on new primary')

        post_scn_value = 'unknown'
        post_scn_time = 'unknown'
        for line in post_scn['stdout'].split('\n'):
            stripped = line.strip()
            if stripped and stripped[0].isdigit():
                parts = stripped.split()
                if len(parts) >= 1: post_scn_value = parts[0]
                if len(parts) >= 2: post_scn_time = ' '.join(parts[1:])
                break

        scn_data['post_failover_scn'] = post_scn_value
        scn_data['post_failover_time'] = post_scn_time

        try:
            scn_data['scn_delta'] = str(int(post_scn_value) - int(scn_data.get('current_scn', 0)))
        except (ValueError, TypeError):
            scn_data['scn_delta'] = 'unable to calculate'

        # RTO metrics
        rto_end = datetime.now(timezone.utc)
        scn_data['rto_failover_duration_sec'] = round((rto_failover_done - rto_prechecks_done).total_seconds())
        scn_data['rto_total_duration_sec'] = round((rto_end - rto_start).total_seconds())
        scn_data['rto_start_time'] = rto_start.strftime('%d-%b-%Y %H:%M:%S UTC')
        scn_data['rto_end_time'] = rto_end.strftime('%d-%b-%Y %H:%M:%S UTC')

        print(f"[RTO] Prechecks: {scn_data['rto_precheck_duration_sec']}s | Failover: {scn_data['rto_failover_duration_sec']}s | Total: {scn_data['rto_total_duration_sec']}s")

        response['failover'] = {'status': 'SUCCESS' if failover_ok else 'FAILED', 'steps': failover_results}
        response['scn_data'] = scn_data
        response['status'] = 'SUCCESS' if failover_ok else 'FAILOVER_FAILED'
        response['summary'] = (
            f"Failover to {cfg['standby_db_unique_name']} {'succeeded' if failover_ok else 'FAILED'}"
            f" | Pre-Failover SCN: {scn_data.get('current_scn', 'unknown')}"
            f" | Post-Failover SCN: {post_scn_value}"
            f" | RTO: {scn_data.get('rto_total_duration_sec', '?')}s"
        )

        if failover_ok:
            put_dr_orchestration_entry(cfg, 'failover', 'SUCCESS', {
                'new_primary': cfg['standby_db_unique_name'],
                'old_primary_down': cfg['primary_db_unique_name'],
                'scn_data': scn_data,
            })

    elif operation == 'failover_prechecks_only':
        response['status'] = 'PASSED'
        response['summary'] = (
            f"Failover prechecks passed. Ready for failover."
            f" | Last SCN: {scn_data.get('current_scn', 'unknown')}"
            f" | Primary reachable: {scn_data.get('primary_reachable', 'unknown')}"
        )

    print(f"[FAILOVER] Response: {json.dumps(response, indent=2, default=str)}")
    return response
