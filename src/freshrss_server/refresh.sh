#!/bin/sh
# Run from the image's root crontab, but keep feed processing unprivileged.
umask 077
read -r started _ </proc/uptime
exit_code=0
su www-data -s /bin/sh -c 'php /var/www/FreshRSS/app/actualize_script.php' \
    >/var/log/freshrss-refresh.log || exit_code=$?
duration_ms=$(LC_ALL=C awk -v started="$started" '{ printf "%.0f", ($1 - started) * 1000 }' /proc/uptime)

outcome=completed
if [ "$exit_code" -ne 0 ]; then
    outcome=failed
    exec >&2
fi
printf 'event=refresh.%s service=freshrss source=cron duration_ms=%s exit_code=%s\n' "$outcome" "$duration_ms" "$exit_code"
exit "$exit_code"
