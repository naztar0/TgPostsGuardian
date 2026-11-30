Development startup:
```shell
docker compose -f docker-compose.base.dev.yml up -d --build
docker exec -it tpg-app sh setup.sh
docker exec -it tpg-app uv run manage.py migrate # if needed
docker exec -it tpg-app uv run manage.py init
# [scan the QR code shown for each account]
docker compose -f docker-compose.gen.dev.yml up -d --build
```

Production startup:
```shell
mkdir -p /srv/tg-posts-guardian/static \
    && chown -R 10001:10001 /srv/tg-posts-guardian \
    && chmod -R 775 /srv/tg-posts-guardian

docker compose -f docker-compose.base.yml up -d --build

# if needed
docker exec -it tpg-app sh setup.sh
docker exec -it tpg-app uv run manage.py migrate 
docker exec -it tpg-app sh -c "cp -r /app/static_build/* /app/static/"

docker exec -it tpg-app uv run manage.py init
# [scan the QR code shown for each account]
docker cp tpg-app:/app/docker-compose.gen.yml .
docker compose -f docker-compose.gen.yml up -d --build
```

Clean up sessions:
```shell
docker exec -it tpg-app uv run manage.py init --skip-login --remove-skipped
```
