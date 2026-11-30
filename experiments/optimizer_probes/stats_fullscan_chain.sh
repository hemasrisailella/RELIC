#!/bin/bash
# Full-scan statistics on every target column, with a plan check around it (compile-only; nothing timed).
#   1. snapshot before   2. UPDATE STATISTICS ... WITH FULLSCAN (12 objects)   3. snapshot after   4. compare
# Stops at the first failure. Run nothing timing-sensitive on the SQL Server meanwhile.
set -e
cd .
P=sqlserver/optimizer_probes
echo "=== 1/4 snapshot before  $(date)"
nice python3 $P/41_stats_fullscan_plans.py --phase before
echo "=== 2/4 update statistics  $(date)"
python3 $P/41b_update_stats_fullscan.py --apply
echo "=== 3/4 snapshot after  $(date)"
nice python3 $P/41_stats_fullscan_plans.py --phase after
echo "=== 4/4 compare  $(date)"
python3 $P/41c_compare_stats_fullscan.py
echo "=== STATS CHAIN DONE  $(date)"
