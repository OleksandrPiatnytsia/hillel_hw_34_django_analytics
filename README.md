# Analytics: аналітика продажів книгарні

[![CI](https://github.com/OleksandrPiatnytsia/hillel_hw_34_django_analytics/actions/workflows/django.yml/badge.svg)](https://github.com/OleksandrPiatnytsia/hillel_hw_34_django_analytics/actions/workflows/django.yml)
![Coverage](https://raw.githubusercontent.com/OleksandrPiatnytsia/hillel_hw_34_django_analytics/badges/coverage.svg)

**Сайт:** https://analytics-web-production-ea74f495.up.railway.app/
(стан сервісу: [`/health/`](https://analytics-web-production-ea74f495.up.railway.app/health/), API: [`/api/docs/`](https://analytics-web-production-ea74f495.up.railway.app/api/docs/))

Друга половина фінального ДЗ Hillel Python Pro: два Django-сервіси, що працюють разом.

- **Книгарня (ProjectA)**:
  [hillel_hw_33_django_ci_cd_deploy](https://github.com/OleksandrPiatnytsia/hillel_hw_33_django_ci_cd_deploy).
  Магазин; кожна зміна замовлення стає подією в RabbitMQ.
- **Analytics (ProjectB)**, цей репозиторій: приймає події, рахує продажі й показує звіти
  аналітикам на сторінках і книгарні через REST API.

Що вміє Analytics:

- **події з RabbitMQ** (`order.created`, `order.paid`, `order.cancelled`): кожна обробляється
  рівно один раз, зламані йдуть у чергу «мертвих» повідомлень (dead letter queue);
- **звіти на сторінках**: дашборд, продажі по днях / тижнях / місяцях, книги, формати, категорії,
  покупці (нові й повторні), скасування; порівняння з попереднім періодом, графіки Chart.js,
  сортування, друк;
- **експорт** звітів у CSV і XLSX через Celery;
- **REST API звітів** для книгарні: JWT, Swagger;
- **щоденний лист** аналітикам з продажами за вчора;
- **бекфіл**: одноразове перенесення старих замовлень книгарні через її API;
- **без персональних даних**: ні імен, ні email, ні адрес; покупець — лише хеш.

## Архітектура

```mermaid
flowchart LR
    subgraph A["Книгарня (ProjectA)"]
        shop["web: магазин<br/>Django + DRF"]
        outbox[("OutboxEvent<br/>у транзакції замовлення")]
        publisher["Celery: публікація<br/>publisher confirms"]
        page["сторінка /analytics/<br/>для менеджерів"]
        backfillapi["/api/analytics/orders/"]
        shop --> outbox --> publisher
    end

    subgraph MQ["RabbitMQ"]
        exchange{{"exchange bookstore.events<br/>(topic)"}}
        queue[["analytics.events<br/>(quorum, durable)"]]
        dead[["analytics.events.dead"]]
        exchange -- "order.*" --> queue
        queue -. "5 невдалих спроб<br/>або зламаний контракт" .-> dead
    end

    subgraph B["Analytics (ProjectB)"]
        consumer["consumer<br/>ack після COMMIT"]
        db[("PostgreSQL<br/>Event, Order, Book,<br/>DailySales")]
        worker["Celery worker + beat<br/>перерахунок днів, експорт, лист"]
        web["web: дашборд, звіти<br/>/api/reports/*"]
        redis[("Redis<br/>кеш, черга Celery")]
        consumer --> db
        worker --> db
        web --> db
        web --> redis
        worker --> redis
    end

    publisher --> exchange
    queue --> consumer
    page -- "REST + JWT<br/>(кеш у Redis книгарні)" --> web
    consumer -. "backfill_orders<br/>REST + JWT" .-> backfillapi
```

- **Події — лише через RabbitMQ.** Надійність: outbox у книгарні (подія пишеться в тій самій
  транзакції, що й замовлення), підтвердження від брокера (publisher confirms), черга на диску,
  підтвердження повідомлення (ack) лише після запису в базу Analytics, черга «мертвих»
  повідомлень, унікальний `event_id` (повтор події нічого не змінює).
- **Книгарня працює й без Analytics:** події чекають в outbox або в черзі, сторінка `/analytics/`
  показує повідомлення про недоступність.
- **REST** лишився для двох речей: звіти для сторінки книгарні і бекфіл.
- Контракт подій описаний у [docs/events.md](docs/events.md).

## Стек

Python 3.13, Django 6.1, Django REST Framework 3.18, simplejwt (JWT), drf-spectacular (Swagger),
PostgreSQL 17, Redis 8, RabbitMQ (kombu), Celery 5.7 (брокер Redis), gunicorn + uvicorn, nginx,
WhiteNoise, Docker Compose, Bootstrap 5, Chart.js 4, openpyxl (XLSX), django-anymail (Brevo),
requests, Sentry, GitHub Actions, Railway. Мови інтерфейсу: українська й англійська.

## Запуск у Docker

RabbitMQ живе в docker compose книгарні, тому **спершу запустіть книгарню**: її мережа
`bookstore_net` має існувати.

```bash
cp .env.example .env          # DJANGO_SECRET_KEY, POSTGRES_PASSWORD, RABBITMQ_* (як у книгарні)
docker compose up -d --build
docker compose exec web python manage.py createsuperuser
```

| Адреса                           | Що це                                   |
|----------------------------------|-----------------------------------------|
| http://localhost:8010/           | дашборд (після входу)                   |
| http://localhost:8010/admin/     | адмінка                                 |
| http://localhost:8010/api/docs/  | Swagger                                 |
| http://localhost:8010/health/    | стан PostgreSQL і Redis                 |
| http://localhost:15672/          | панель RabbitMQ (compose книгарні)      |

Сервіси: `nginx`, `web`, `db`, `redis`, `celery`, `celery-beat`, `consumer`. Порти інші, ніж у
книгарні (8000 / 5432 / 6379), тож обидва проєкти працюють одночасно.

**Зв'язок з книгарнею в Docker** іде через Mac: книгарня звертається до
`http://host.docker.internal:8010`, Analytics — до `http://host.docker.internal:8000`.

Перенесення старих замовлень книгарні (один раз; потрібен акаунт `analytics-service` книгарні в
`BOOKSTORE_API_USERNAME` / `BOOKSTORE_API_PASSWORD`):

```bash
docker compose exec consumer python manage.py backfill_orders
```

## Запуск локально (runserver)

```bash
pip install -r requirements-dev.txt
docker compose up -d db redis            # PostgreSQL на :5433, Redis на :6380
python manage.py migrate
python manage.py runserver 8011
```

## Доступи

| Група     | Що може                                                           |
|-----------|-------------------------------------------------------------------|
| Analysts  | дашборд, звіти, експорт, щоденний лист (`users.view_analytics`)   |
| Services  | REST API звітів з JWT (`users.use_reports_api`); акаунт книгарні `bookstore-service` |

Групи створює `migrate`. Акаунти створює адміністратор, реєстрації немає. Журнал подій бачать лише
суперкористувачі.

## REST API

```bash
# токен (живе 15 хвилин)
curl -X POST http://localhost:8010/api/token/ -H "Content-Type: application/json" \
     -d '{"username": "bookstore-service", "password": "..."}'
# звіт
curl "http://localhost:8010/api/reports/summary/?period=30" -H "Authorization: Bearer <access>"
```

| Ендпоінт                    | Що повертає                                       |
|-----------------------------|---------------------------------------------------|
| `/api/reports/summary/`     | підсумки періоду, попереднього періоду і зміни у % |
| `/api/reports/daily/`       | кожен день періоду                                |
| `/api/reports/top-books/`   | найкращі книги (`?limit=1..50`)                   |
| `/api/reports/formats/`     | паперові, електронні, аудіо                       |

Період: `?period=7|30|90` або `?from=YYYY-MM-DD&to=YYYY-MM-DD` (до 366 днів). Гроші — рядки з
двома знаками (`"1234.50"`). Повна схема — у Swagger: `/api/docs/`.

## Звіти

- **День звіту** — календарний день за Києвом (база зберігає UTC).
- Замовлення рахується в день, коли його **створили**; його оплата і скасування — теж.
- **Виручка** — замовлення, які не скасовані; оплачена виручка — окрема колонка.
- Нова подія позначає свій день як «змінений» (`reports.DirtyDay`) у тій самій транзакції.
  Celery beat кожні 10 хвилин перераховує позначені дні й сьогодні, о 01:00 UTC — ще раз учора.
- Відповіді звітів кешуються в Redis; кеш скидається після кожного перерахунку.

## CI/CD

`.github/workflows/django.yml` на кожен push і pull request:

```
lint (black, flake8) ──┐
                       ├──> docker (образ; push у Docker Hub лише з main)
test (pytest) ─────────┘
```

- тести на PostgreSQL, мінімум 70% покриття, звіт покриття як артефакт;
- з `main` бейдж покриття пушиться в гілку `badges` (без зовнішніх сервісів);
- Railway деплоїть `main` лише після зеленого CI (Wait for CI).

## Деплой на Railway

Analytics і RabbitMQ живуть у тому самому Railway-проєкті, що й книгарня.

```
GitHub (main) ── CI зелений ──► Railway: збірка з Dockerfile
   ├─ analytics-web        gunicorn + uvicorn, свій домен, /health/
   ├─ analytics-worker     celery worker -B (Beat усередині)
   ├─ analytics-consumer   python manage.py consume_events
   ├─ analytics-postgres
   ├─ analytics-redis
   └─ rabbitmq             лише внутрішня мережа (*.railway.internal)
```

| Сервіс | Звідки | Команда запуску | Що ще |
|---|---|---|---|
| `analytics-web` | GitHub-репозиторій | з Dockerfile (`gunicorn config.asgi:application`) | Generate Domain; Healthcheck Path `/health/`; Wait for CI |
| `analytics-worker` | той самий репозиторій | `celery -A config worker -B --loglevel=info --concurrency=2 --schedule=/tmp/celerybeat-schedule` | 1 репліка (Beat має бути один); Wait for CI |
| `analytics-consumer` | той самий репозиторій | `python manage.py consume_events` | 1 репліка (події одного замовлення по черзі); Wait for CI |
| `analytics-postgres` | шаблон PostgreSQL | — | дає `DATABASE_URL` |
| `analytics-redis` | шаблон Redis | — | дає `REDIS_URL` |
| `rabbitmq` | шаблон RabbitMQ | — | Volume; без публічного домену |

- Міграції робить лише `analytics-web` (`docker-entrypoint.sh` перед gunicorn); команди worker і
  consumer замінюють entrypoint.
- Файли експорту лежать у базі, а не на диску: web і worker на Railway не мають спільного диска.
- REST між сервісами йде через публічні HTTPS-домени, RabbitMQ — через внутрішню мережу.

**Змінні** (`${{...}}` — посилання Railway на інший сервіс):

| Змінна | web | worker | consumer |
|---|---|---|---|
| `DJANGO_SECRET_KEY` | новий ключ | той самий | той самий |
| `DJANGO_ALLOWED_HOSTS` | не потрібна (домен додається сам з `RAILWAY_PUBLIC_DOMAIN`) | `${{analytics-web.RAILWAY_PUBLIC_DOMAIN}}` (без неї production-налаштування не стартують) | те саме, що у worker |
| `DATABASE_URL` | `${{analytics-postgres.DATABASE_URL}}` | те саме | те саме |
| `REDIS_URL` | `${{analytics-redis.REDIS_URL}}` | те саме | те саме |
| `RABBITMQ_URL` | — | — | `${{RabbitMQ.RABBITMQ_PRIVATE_URL}}` (внутрішня адреса `rabbitmq.railway.internal`) |
| `SITE_URL` | `https://${{RAILWAY_PUBLIC_DOMAIN}}` | `https://${{analytics-web.RAILWAY_PUBLIC_DOMAIN}}` | — |
| `BOOKSTORE_API_URL` | — | — | `https://<домен книгарні>` |
| `BOOKSTORE_API_USERNAME`, `BOOKSTORE_API_PASSWORD` | — | — | акаунт `analytics-service` книгарні |
| `BREVO_API_KEY`, `EMAIL_FROM` | — | `${{worker.BREVO_API_KEY}}`, `${{worker.EMAIL_FROM}}` (як у книгарні; лист шле worker) | — |
| `SENTRY_DSN`, `SENTRY_ENVIRONMENT=production` | так | так | так |

**Перший запуск** (Railway CLI):

```bash
railway ssh --service analytics-web -- python manage.py createsuperuser
railway ssh --service analytics-consumer -- python manage.py backfill_orders
```

Акаунт `bookstore-service` (група Services) створюється в адмінці; його пароль — у змінній
`ANALYTICS_API_PASSWORD` книгарні.

## Тести і стиль коду

```bash
pytest                 # покриття, падає нижче 70%
black --check . && flake8
pre-commit install     # один раз після клонування: black + flake8 перед кожним комітом
```

Тести в `tests/unit` і `tests/integration`: контракт подій, обробка та ідемпотентність,
consumer і команди черги, перерахунок днів, сторінки звітів, експорт, REST API, бекфіл (книгарня
підмінена), лист, переклади.

## AI Usage

Інструмент — **Claude Code** у терміналі: читав код обох репозиторіїв, писав код і тести,
запускав тести й лінтери. Архітектуру й рішення на кожному етапі обирав автор; команди, що
змінюють середовище (`pip`, `git commit`, `docker compose`, міграції), виконувалися вручну.

## Ліцензія

MIT
