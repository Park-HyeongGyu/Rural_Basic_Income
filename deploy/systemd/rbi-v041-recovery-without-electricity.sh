#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

# One-off v0.4.1 recovery, run by the host user owning the Podman containers.
# Deploy the image and back up PostgreSQL before invoking this script.
# Electricity raw and clean are excluded; the shared exporter still exports
# existing electricity tables along with all other raw/clean tables.
rbi_end_period=202611
rbi_raw_sources=household,population,mover,local_currency,migration_od
rbi_clean_datasets=population,mover,household,local_currency,migration_od,migration_web

trap 'echo "FAILED at line ${LINENO}; rbi-update.timer remains stopped." >&2' ERR

if [[ $(loginctl show-user "$(id -un)" --property=Linger --value) != yes ]]; then
    echo 'Enable user lingering before starting detached recovery.' >&2
    exit 1
fi
systemctl --user stop rbi-update.timer
rbi_update_state=$(systemctl --user show rbi-update.service --property=ActiveState --value)
case "$rbi_update_state" in
    inactive|failed) ;;
    *) echo "rbi-update.service is ${rbi_update_state}; wait for it to finish." >&2; exit 1 ;;
esac
rbi_previous_state=$(systemctl --user show rbi-v041-recovery.service --property=ActiveState --value)
case "$rbi_previous_state" in
    inactive|failed) ;;
    *) echo "Previous recovery is ${rbi_previous_state}; stop it only after confirming it has finished." >&2; exit 1 ;;
esac

rbi_log_dir=$(mktemp -d "${TMPDIR:-/tmp}/rbi-v041-without-electricity.XXXXXX")
echo "Step logs: ${rbi_log_dir}"

echo 'STEP 4: force-refresh all five sources, 202607 through 202611'
podman exec rbi-web rbi update \
    --sources "$rbi_raw_sources" --raw-only \
    --start-period 202607 --end-period "$rbi_end_period" \
    --force-raw 2>&1 | tee "${rbi_log_dir}/force-raw.log"

# Missing new months follow the CLI's unavailable/retry policy. An old
# successful month that could not be refreshed requires review before clean.
if grep -Eq '^  [0-9]{6} [a-z_]+: skipped_unavailable_existing([[:space:]]|$)' \
    "${rbi_log_dir}/force-raw.log"; then
    echo 'STOPPED: a forced month kept its previous raw data. Review the log before rebuilding clean.' >&2
    exit 1
fi

echo 'STEP 5: rebuild the six selected clean datasets and export CSV'
podman exec rbi-web rbi clean \
    --datasets "$rbi_clean_datasets" \
    --start-period 202607 --end-period "$rbi_end_period" \
    --rebuild --export

echo 'STEP 6a: first national housing month (202401)'
podman exec rbi-web rbi update \
    --sources housing --raw-only \
    --start-period 202401 --end-period 202401 --export \
    2>&1 | tee "${rbi_log_dir}/housing-first-month.log"

# Require actual data for every API before starting the full housing backfill.
for rbi_kind in single_house apartment row_house officetel; do
    for rbi_contract in sale rent; do
        if ! grep -Eq "^  202401 housing_${rbi_kind}_${rbi_contract}: (downloaded_written|downloaded_skipped|skipped_existing) rows=[1-9][0-9]*$" \
            "${rbi_log_dir}/housing-first-month.log"; then
            echo "STOPPED: first month incomplete for housing_${rbi_kind}_${rbi_contract}." >&2
            exit 1
        fi
    done
done

echo 'STEP 6b: housing backfill, 202401 through 202611'
podman exec rbi-web rbi update \
    --sources housing --raw-only \
    --start-period 202401 --end-period "$rbi_end_period" --export

podman exec rbi-web rbi status --sources "$rbi_raw_sources",housing
echo 'COMMANDS FINISHED. Electricity is still pending. Review logs before manually resuming rbi-update.timer.'
