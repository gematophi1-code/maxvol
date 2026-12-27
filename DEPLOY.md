# MAXVOL на VPS с Ubuntu 24.04

План рассчитан на Linux x86-64 с 2 vCPU, 4 ГБ памяти и 45 ГБ диска. Количество одновременных каналов зависит от CPU и сети. До проверки на VPS не считайте 15 каналов гарантированной ёмкостью.

## 1. Что установить

Используйте [инструкцию Docker для Ubuntu](https://docs.docker.com/engine/install/ubuntu/) для установки Docker Engine и плагина Compose. Для панели понадобится Python на хосте. Выполните в административной сессии Ubuntu.

```bash
sudo apt update
sudo apt install -y python3-venv unzip curl
docker compose version
sudo adduser --disabled-password --gecos "" maxvol
sudo install -d -o maxvol -g maxvol -m 750 /opt/maxvol
sudo usermod -aG docker maxvol
# Для доступа к /opt/maxvol из обычной SSH-сессии администратора
sudo usermod -aG maxvol "$(id -un)"
```

Если пользователь maxvol уже создан, пропустите adduser. Последнюю команду выполните из-под своего SSH-пользователя и войдите по SSH заново для применения группы. Участники группы docker получают [расширенные права на хосте](https://docs.docker.com/engine/install/linux-postinstall/). Выделите для панели отдельную учётную запись. Открывать в интернет порты 8765, 8768 и 4416 не нужно. Панель не имеет отдельного пароля и предназначена для однопользовательского VPS с доступом через SSH.

## 2. Загрузить файлы

На компьютере в профиле SSH с именем maxvol укажите адрес VPS и свою административную учётную запись. Профиль хранится в файле %USERPROFILE%\.ssh\config. Имя пользователя SSH зависит от провайдера.

```text
Host maxvol
    HostName IP_ВАШЕГО_VPS
    User ВАШ_ПОЛЬЗОВАТЕЛЬ
```

Проверьте вход через ssh maxvol. В PowerShell из каталога проекта выполните команды ниже. Сборщик включает в архив только файлы развёртывания. Токен, музыка, журналы и состояние компьютера остаются на месте.

```powershell
.\venv\Scripts\python.exe -m pytest -q
docker-compose config -q
.\venv\Scripts\python.exe release.py
Get-FileHash .\maxvol-release.zip -Algorithm SHA256
scp maxvol-release.zip maxvol:~/maxvol-release.zip
ssh maxvol
```

Продолжайте только после успешных проверок. В сессии на VPS сравните результат `sha256sum ~/maxvol-release.zip` с локальным хешем до распаковки. При несовпадении повторите передачу.

```bash
sudo install -o maxvol -g maxvol -m 600 ~/maxvol-release.zip /opt/maxvol/release.zip
cd /opt/maxvol
sudo -u maxvol unzip -o release.zip
sudo -u maxvol python3 -m venv .venv
sudo -u maxvol .venv/bin/python -m pip install aiohttp==3.14.4 python-dotenv==1.2.3
sudo -u maxvol sh -c 'umask 077; test -f .env || cp .env.example .env'
sudo -u maxvol nano .env
```

Заполните DISCORD_TOKEN прямо на VPS, оставьте MONITOR_PORT=8765. Не присылайте токен в чат. При обновлении существующий .env сохраняется.

## 3. Собрать и запустить

Для обновления действующей установки сначала выполните шаг 5. При переходе с версии без панели YouTube обязательно подготовьте каталог .youtube и пересоздайте контейнер.

Каталог `.youtube` принадлежит maxvol и закрыт для остальных пользователей хоста (0700). В контейнер только для чтения подключается вложенный каталог shared. Сохраните права родительского каталога, поскольку процесс бота имеет другой UID и читает файл внутри shared с правами 0644. Не публикуйте и не архивируйте этот каталог. Подробности в [инструкции панели](MONITOR.md).

```bash
cd /opt/maxvol
sudo -u maxvol .venv/bin/python -c 'import youtube_session as yt; yt.prepare(True)'
sudo -u maxvol docker compose config -q
sudo -u maxvol docker compose pull bgutil
sudo -u maxvol docker compose build
sudo -u maxvol docker compose run --rm --no-deps -T --entrypoint sh bot -ec 'python -m pip check && python -c "import bot, davey, nacl, yandex_music; assert bot.TOKEN and bot.TOKEN.strip()" && ffmpeg -version && deno --version && test -w logs && test -w downloads'
sudo install -m 644 maxvol-panel.service /etc/systemd/system/maxvol-panel.service
sudo systemctl daemon-reload
sudo systemctl enable --now maxvol-panel
```

Дождитесь конца сеанса и остановите локальную копию бота до запуска серверной. Блокировка одного экземпляра работает только в пределах одного компьютера или контейнера. Очередь из Windows автоматически на VPS не переносится. Команда проверки образа выше не запускает bot.main() и не подключается к Discord.

```bash
sudo -u maxvol docker compose up -d --wait --wait-timeout 180
sudo -u maxvol docker compose ps
sudo -u maxvol docker compose logs --tail=40 bot
```

На Windows откройте MAXVOL-VPS.cmd, оставьте окно SSH открытым и перейдите на http://127.0.0.1:8768. Закрытие SSH завершает доступ к панели, бот остаётся на VPS. Для локального режима по-прежнему используется MAXVOL.cmd и порт 8766. Не запускайте обе копии бота с одним токеном.

## 4. Приёмка

1. Убедитесь, что оба контейнера работают, статус bot стал healthy и панель показывает подключение Discord. Проверка Docker подтверждает доступность HTTP, а не воспроизведение звука.
2. Проверьте /ping, затем /play по одному треку каждого источника. Убедитесь, что слышен звук. Проверьте /next, /pause и /resume.
3. Оставьте два трека и перезапустите бота кнопкой в панели. Со слушателем в прежнем канале текущий трек начнётся сначала. Пустой канал бот будет проверять примерно каждые 10 секунд до истечения 24 часов.
4. Увеличивайте число одновременных каналов поэтапно до 3, 6, 10 и 15. Смотрите на паузы между треками, свободную память, задержку цикла и число ожидающих загрузок. Если звук прерывается, вернитесь к предыдущей нагрузке. Для проверки памяти контейнеров используйте docker stats --no-stream.
5. Если панель не отвечает, проверьте sudo systemctl status maxvol-panel и sudo journalctl -u maxvol-panel -n 40. Браузерные уведомления действуют только пока вкладка работает.

## 5. Обновление и копии

### Установка новой панели на действующий VPS

Один раз передайте архив по шагу 2. Сначала сохраните прежние файлы и образ по инструкции ниже. Распакуйте архив в /opt/maxvol, оставив .env и тома на месте. Проверьте конфигурацию Compose и выполните `sudo systemctl restart maxvol-panel`. Для первого переключения нажмите «Собрать из файлов VPS». Дальше обновляйте образ через панель. При изменениях launcher.py, vps.py, monitor.html, настроек Compose или службы повторно установите соответствующие файлы на хосте. Образ бота не меняет файлы самой панели, bgutil, секреты и структуру данных.

### GitHub Actions и релизы

В репозитории gematophi1-code/maxvol настройте Actions и права на публикацию пакетов. Workflow проверяет master, запросы на слияние и теги, собирает архив и тестирует запуск импортов в контейнере Linux. По понедельникам в сводке доступны устаревшие пакеты Python. Только отправка тега vX.Y.Z запускает публикацию образа. Защитите создание тегов и используйте уникальные версии. Перед публикацией проверьте состав коммита и права доступа к репозиторию.

Пример для первого релиза из проверенного коммита master в PowerShell.

```powershell
git status --short
git push origin master
git tag -a v1.0.0 -m "MAXVOL 1.0.0"
git push origin v1.0.0
```

Дождитесь успешного publish. Для приватного пакета выполните на VPS однократно `sudo -H -u maxvol docker login ghcr.io -u ИМЯ_GITHUB` и введите в приглашении токен с read:packages. Не помещайте его в .env. В панели введите v1.0.0 и нажмите «Установить релиз». Допускаются только версии из ghcr.io/gematophi1-code/maxvol. Для другого репозитория измените REGISTRY в vps.py.

При работающем контейнере панель подготавливает образ до остановки, сохраняет прежний как maxvol-bot:rescue и пересоздаёт только bot. После подтверждения healthy и ready сохраняет прежний образ как maxvol-bot:previous. При провале проверки автоматически пытается вернуть исходный образ. При сбое самой панели во время операции проверьте фактический образ и восстановите rescue вручную, если нужно.

```bash
cd /opt/maxvol
sudo -u maxvol docker image tag maxvol-bot:rescue maxvol-bot:latest &&
sudo -u maxvol docker compose up -d --no-build --no-deps --pull never --force-recreate --wait --wait-timeout 180 bot
```

После каждой смены версии проверьте звук. Для релизов с изменениями формата данных заранее подготовьте совместимую копию. Не удаляйте теги previous и rescue при очистке диска.

### Управление из Telegram

Используйте отдельного бота, созданного в @BotFather. Отключите добавление в группы через /setjoingroups. Для управления нужны исходящие HTTPS-запросы к api.telegram.org. Не запускайте другие процессы getUpdates с этим токеном и не подключайте webhook. Порты VPS для Telegram открывать не нужно.

На действующем VPS сначала установите обновлённые файлы панели из архива, включая telegram_panel.py, vps.py, launcher.py и usage_stats.py. Для счётчика слушателей обновите образ бота. На хосте выполните следующие команды.

```bash
cd /opt/maxvol
sudo -u maxvol sh -c 'umask 077; touch .panel.env; chmod 600 .panel.env'
sudo -u maxvol nano .panel.env
```

Запишите токен и числовой ID своего личного аккаунта. Значения ниже оставлены пустыми. Не отправляйте токен в чат, не записывайте его в .env контейнера и не передавайте в аргументах команд.

```dotenv
TELEGRAM_BOT_TOKEN=
TELEGRAM_OWNER_ID=
```

Если свой ID неизвестен, до включения управления сохраните только токен и пустую строку TELEGRAM_OWNER_ID=. Из личного чата с новым ботом отправьте уникальную фразу. В /opt/maxvol выполните команду ниже, затем введите эту же фразу в терминале. Она выводит ID только при совпадении текста, отправителя и личного чата. Код не сохраняет ID автоматически. Не используйте чужие сообщения.

```bash
sudo -u maxvol .venv/bin/python - <<'PY'
from dotenv import dotenv_values
from getpass import getpass
import asyncio, aiohttp

async def identify():
    token = dotenv_values(".panel.env", interpolate=False)["TELEGRAM_BOT_TOKEN"]
    phrase = getpass("Ваша уникальная фраза из Telegram: ")
    async with aiohttp.ClientSession() as session:
        try:
            async with session.post(f"https://api.telegram.org/bot{token}/getUpdates",
                                    json={"timeout": 1}, allow_redirects=False) as response:
                updates = (await response.json())["result"]
        except Exception:
            raise SystemExit("Проверьте токен и доступность Telegram")
    ids = set()
    for update in updates:
        msg = update.get("message", {})
        chat = msg.get("chat", {})
        if (phrase and msg.get("text") == phrase and chat.get("type") == "private"
                and msg.get("from", {}).get("id") == chat.get("id")):
            ids.add(chat["id"])
    print(ids.pop() if len(ids) == 1 else "Нет однозначного совпадения, повторите с новой фразой")

asyncio.run(identify())
PY
```

Впишите полученное число в TELEGRAM_OWNER_ID через nano. Выполните `sudo systemctl restart maxvol-panel` и отправьте /start в личном чате. Проверьте /status и кнопку «За сегодня». Под другой учётной записью бот должен молчать. Проверьте также «Проверить Telegram» в веб-панели. Чужие запросы, группы и каналы не получают данных. При наличии TELEGRAM_OWNER_ID сообщения и команды привязаны к этому ID. Неверное или пустое значение отключает Telegram. Старый положительный TELEGRAM_CHAT_ID без строки TELEGRAM_OWNER_ID разрешает только уведомления. Удалите старую настройку при переходе.

Отчёт за вчера приходит с 09:00 МСК. Проверка выполняется каждые пять минут до конца дня. Дата последнего успешного отчёта хранится в .telegram-report. Для немедленного отключения управления очистите TELEGRAM_OWNER_ID и перезапустите панель. При утечке токена отзовите его в @BotFather. Защитите свой аккаунт Telegram двухэтапной аутентификацией. Доступ через SSH и веб-панель остаётся отдельным способом администрирования.

### Копии на компьютере

Для полного переноса конфигурации, работающего кода и состояния см. [восстановление на новом VPS](RECOVERY.md). Ниже описана отдельная выгрузка анонимных счётчиков.

В Windows используется тот же профиль SSH maxvol-panel с ключом, что и для панели. Отдельный канал SSH передаёт запрос к /api/usage на 127.0.0.1:8768. Открывать браузер и запускать MAXVOL-VPS.cmd не требуется. На VPS должны работать панель и монитор бота.

Для первой установки выполните `.\register-backup.ps1` из корня проекта в PowerShell. Задача MAXVOL-Usage-Backup запускается в 18:00 по времени Windows и при входе пользователя. При ошибке предусмотрены три повтора с интервалом 15 минут. Нужны включённый компьютер, сеанс пользователя, доступ к проекту и сеть. Разовый запуск вручную — `.\venv\Scripts\python.exe backup.py`.

Файл `backups/usage-ГГГГ-ММ-ДД.json` содержит все доступные суточные счётчики за период до 90 дней. При повторном запуске за ту же дату он обновляется после проверки данных. Старые даты автоматически не удаляются. В `backups/last-run.json` записан результат последней попытки. Значение ok означает успешную выгрузку, empty означает отсутствие первых данных, failed означает ошибку. Для восстановления нужен именно файл usage. Очереди, аудио, сессии, ключи и настройки в выгрузку не входят.

### Ручное обновление и копия файлов хоста

Храните исходники релиза в Git, включая тесты и файлы VPS. Перед фиксацией проверьте `git status --short` и добавляйте файлы выборочно. Запишите версию, SHA256 архива и результат приёмки. Скачайте аналитику через панель. Храните резервную копию настроек отдельно от архива, в зашифрованном хранилище. Сохраните параметры старой версии, если меняете их.

Выполните шаг 2 до сверки SHA256 включительно. До замены release.zip на VPS сохраните работающий образ и соответствующий ему архив. Пример рассчитан на стандартный проект maxvol в /opt/maxvol, один предыдущий релиз и неизменные имена сервисов. Проверьте, что release.zip действительно соответствует работающей версии. Не заменяйте резервную копию после неудачного обновления.

```bash
cd /opt/maxvol
sudo -u maxvol sh -ec '
  id=$(docker compose ps -q bot)
  test -n "$id"
  image=$(docker inspect --format "{{.Image}}" "$id")
  test -s release.zip
  cp release.zip previous.zip
  docker image tag "$image" maxvol-bot:previous
'
```

При ошибке остановитесь. Установите новый release.zip и распакуйте его по шагу 2. Повторите подготовку .youtube, проверку Compose, загрузку bgutil, сборку и проверку образа по шагу 3. Пока идут проверки, оставьте старый контейнер работающим. Если изменились зависимости панели или unit, обновите их по шагам 2 и 3. В период без слушателей выполните следующие команды.

```bash
cd /opt/maxvol
sudo systemctl restart maxvol-panel
sudo -u maxvol docker compose up -d --no-build --wait --wait-timeout 180
sudo -u maxvol .venv/bin/python -c 'import json,urllib.request; s=json.load(urllib.request.urlopen("http://127.0.0.1:8765/api/status",timeout=5)); print({k:s[k] for k in ("ready","voice","playing","waiting","errors","lag")}); raise SystemExit(0 if s["ready"] else 1)'
```

Для другого MONITOR_PORT замените 8765. При ready=False повторите проверку через минуту и проверьте журнал. Повторите приёмку по шагу 4. После изменения .env применяйте `docker compose up -d`, обычный restart сохраняет старое окружение контейнера.

### Ручной откат файлов хоста и образа

Если после обновления не работает подключение или воспроизведение, сначала проверьте журнал и доступность внешнего сервиса. При регрессии верните прежние настройки и зависимости панели, если они менялись. Для стандартного имени образа maxvol-bot:latest выполните команды ниже. При изменении схемы данных заранее проверьте совместимость со старой версией. Не удаляйте тома. Сохранённый тег защищает только образ бота, для bgutil нужен доступный образ из старого Compose.

```bash
cd /opt/maxvol
sudo -u maxvol sh -ec '
  unzip -tq previous.zip
  docker image inspect maxvol-bot:previous >/dev/null
  unzip -oq previous.zip
  docker compose config -q
  docker image tag maxvol-bot:previous maxvol-bot:latest
  docker compose up -d --no-build --wait --wait-timeout 180
  cp previous.zip release.zip
'
sudo install -m 644 maxvol-panel.service /etc/systemd/system/maxvol-panel.service
sudo systemctl daemon-reload
sudo systemctl restart maxvol-panel
```

Проверьте ready и звук повторно. При провале сборки до переключения также восстановите файлы, чтобы панель случайно не запустила отвергнутую версию.

### Регламент

- Панель проверяет HTTP и ready каждые 30 секунд. Настройте отдельную внешнюю проверку доступности VPS. Не открывайте панель в интернет. Проверка Docker сама не перезапускает зависший процесс.
- Ежедневно проверяйте свободное место и резервные копии вне VPS. При остатке менее 5 ГБ проверьте расход через `df -h` и `sudo -u maxvol docker system df`. В панели следите за ростом очереди загрузок и ошибками по источникам, память контейнеров сверяйте с `sudo -u maxvol docker stats --no-stream`.
- Еженедельно проверяйте обновления yt-dlp, EJS, Deno, bgutil, discord.py и голосовых библиотек. Обновляйте связанные компоненты вместе, фиксируйте версии и прогоняйте тесты и приёмку. При массовых ошибках источника проверяйте его сразу.
- Ежемесячно проверяйте восстановление копии и откат на отдельном стенде с тестовым токеном. Для обновления базового образа используйте `sudo -u maxvol docker compose build --pull` в рамках планового релиза.

### Восстановление аналитики

Временное аудио находится в томе music_cache. Служебные данные в monitor_logs сохраняются между пересозданиями контейнеров. Не удаляйте тома при обновлении. Автокопии аналитики находятся в /app/logs/backups внутри контейнера. Чтобы вернуть файл, сохраните текущую копию, остановите бота, затем поместите выбранный JSON вместо usage.json. Пример для заранее загруженного в /opt/maxvol/restore.json файла, доступного пользователю maxvol.

```bash
cd /opt/maxvol
sudo -u maxvol docker compose stop bot
sudo -u maxvol docker compose run --rm --no-deps -T --entrypoint python bot -c 'import json,sys; from pathlib import Path; data=json.load(sys.stdin); assert isinstance(data,dict); Path("logs/usage.json").write_text(json.dumps(data))' < restore.json
sudo -u maxvol docker compose up -d
```

Снимки на том же диске не защищают от потери VPS. Периодически скачивайте JSON на компьютер. Подробности в [MONITOR.md](MONITOR.md).

### Яндекс Музыка

Для прямого воспроизведения укажите YANDEX_MUSIC_TOKEN в локальном .env на машине, где работает бот. На VPS настройка отдельная. Не включайте токен в архив или журнал. После обновления зависимостей перезапустите бота. Для Docker выполните docker-compose up -d --build. Используется неофициальная библиотека yandex-music. При отсутствии токена, недоступности полного MP3 или отказе сервиса бот ищет запись на YouTube. Лимиты диска, размера и длительности сохраняются.

### VK Музыка

Открытые плейлисты вида https://vk.ru/music/playlist/-123_45 можно передавать в /play без токена. VK иногда показывает в виджете только первые пять треков. Бот сообщает, сколько записей получил, если список неполный или размер неизвестен. Для остальных записей и одиночных ссылок вида https://vk.com/audio-123_456 предусмотрен VK_MUSIC_TOKEN в .env с разрешением на audio.get и audio.getById. Доступ к этим методам есть не у всех приложений. Подписка сама по себе его не гарантирует. Не отправляйте токен в Discord или чат.

Лимит списка — 100 позиций. Если доступны метаданные, но нет полного MP3, бот ищет запись по исполнителю, названию и длительности на YouTube. Без метаданных поиск невозможен. Сокращённые ссылки и ссылки без числовых идентификаторов не поддерживаются. Для VPS обновите код и пересоберите контейнер командой docker-compose up -d --build.
