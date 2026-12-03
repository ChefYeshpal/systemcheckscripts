#!/usr/bin/env bash
########################################################################
# archive.sh - compress old log files to save disk space
# Part of systemcheckscripts. Run `./archive.sh help` for usage.
#
# Gzips every logs/<monitor>/YYYYMMDD_<monitor>.csv that is older than N
# days (default 30). Nothing is deleted: analyze/report.py and
# analyze/trends.py read the .csv.gz files directly. The date comes from
# the file NAME, and files from the last 2 days are never touched, so a
# running logger is never disturbed.
########################################################################

set -u

SCS_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCS_LOG_DIR="${SCS_LOG_DIR:-${SCS_ROOT}/logs}"

usage() {
	cat <<'EOF'
archive.sh - compress old log files (nothing is deleted)

Usage: ./archive.sh [--days N] [--dry-run]

  --days N, -d N   compress logs older than N days (default 30, minimum 2)
  --dry-run, -n    only show what would be compressed
  help             this message

Compressed logs (.csv.gz) are still read by report.py and trends.py.
EOF
}

days=30
dry_run=0

while [[ $# -gt 0 ]]; do
	case "$1" in
		help | -h | --help)
			usage
			exit 0
			;;
		--days | -d)
			if [[ ! "${2:-}" =~ ^[0-9]+$ ]] || ((${2} < 2)); then
				printf 'Invalid --days value: %s (use a whole number, 2 or more)\n' "${2:-}" >&2
				exit 1
			fi
			days="$2"
			shift 2
			;;
		--dry-run | -n)
			dry_run=1
			shift
			;;
		*)
			printf 'Unknown option: %s\n\n' "$1" >&2
			usage >&2
			exit 1
			;;
	esac
done

if ! command -v gzip >/dev/null 2>&1; then
	printf 'gzip is not installed.\n' >&2
	exit 1
fi

cutoff="$(date -d "${days} days ago" +%Y%m%d)"
files=0
saved=0
failed=0

for f in "${SCS_LOG_DIR}"/*/[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]_*.csv; do
	[[ -f "${f}" ]] || continue
	base="${f##*/}"
	day="${base:0:8}"
	((10#${day} < 10#${cutoff})) || continue

	if [[ -e "${f}.gz" ]]; then
		printf 'Skipping %s: %s.gz already exists\n' "${f}" "${base}" >&2
		continue
	fi

	if ((dry_run)); then
		printf 'would compress %s\n' "${f#"${SCS_LOG_DIR}"/}"
		files=$((files + 1))
		continue
	fi

	before="$(stat -c %s "${f}")"
	if nice -n 10 gzip -9 -- "${f}" && gzip -t -- "${f}.gz"; then
		after="$(stat -c %s "${f}.gz")"
		saved=$((saved + before - after))
		files=$((files + 1))
	else
		printf 'Could not compress %s\n' "${f}" >&2
		failed=$((failed + 1))
	fi
done

if ((dry_run)); then
	printf '%d file(s) older than %d days would be compressed.\n' "${files}" "${days}"
elif ((files == 0 && failed == 0)); then
	printf 'Nothing to compress (no logs older than %d days).\n' "${days}"
else
	printf 'Compressed %d file(s), saved %d KB.\n' "${files}" $((saved / 1024))
fi
((failed == 0))
