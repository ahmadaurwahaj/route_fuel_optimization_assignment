#!/usr/bin/env sh
set -e

echo "Waiting for Postgres at ${DB_HOST:-db}:${DB_PORT:-5432}..."
until pg_isready -h "${DB_HOST:-db}" -p "${DB_PORT:-5432}" -U "${DB_USER:-postgres}" >/dev/null 2>&1; do
  sleep 1
done
echo "Postgres is up."

python manage.py migrate --noinput

# Load fuel data only if the table is empty, so restarts are fast.
COUNT=$(python manage.py shell -c "from route.models import FuelStation; print(FuelStation.objects.count())" 2>/dev/null | tail -1)
if [ "$COUNT" = "0" ]; then
  echo "Loading fuel prices..."
  python manage.py load_fuel_prices
else
  echo "Fuel data already present ($COUNT stations); skipping load."
fi

exec gunicorn config.wsgi:application \
  --bind 0.0.0.0:8000 \
  --workers "${GUNICORN_WORKERS:-2}" \
  --access-logfile -
