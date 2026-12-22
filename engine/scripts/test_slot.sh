# Sourced by scripts/tester.sh and scripts/run_tests.sh: one test run per slot (flock on
# $ORCH_DIR/test.lock.<n>, n = 1..TEST_SLOTS, default 1), then the load guard (load1 >= cores: wait up to 15 min).
# take_test_slot [fd-mode]: holds the slot on fd 9 until the caller exits. "<" opens the lock read-only
# (flock works on any fd; for callers that may not write in ORCH_DIR). Run the test commands with `9>&-`
# so an orphaned test process of a killed caller does not keep the slot locked.
take_test_slot() {
  local mode="${1:->}" n got=0
  while [ "$got" = 0 ]; do
    for n in $(seq 1 "${TEST_SLOTS:-1}"); do
      [ -e "$ORCH_DIR/test.lock.$n" ] || : > "$ORCH_DIR/test.lock.$n" 2>/dev/null
      if [ "$mode" = "<" ]; then exec 9<"$ORCH_DIR/test.lock.$n"; else exec 9>"$ORCH_DIR/test.lock.$n"; fi
      if flock -n 9; then got=1; break; fi
    done
    [ "$got" = 1 ] || sleep 10
  done
  for n in $(seq 1 15); do   # a busy host: wait up to 15 minutes, then run anyway
    python3 -c "import os,sys; sys.exit(0 if os.getloadavg()[0] < $(nproc) else 1)" && break
    sleep 60
  done
}
