# MAXVOL — восстановление на чистом VPS

Сохраните **recovery.key** из `%USERPROFILE%\.ssh\maxvol-recovery` отдельно от компьютера и архивов, например в менеджере паролей. Для восстановления нужны этот ключ, файл `maxvol-*.zip.age` и скрипт `restore_maxvol.py` из MAXVOL-restore-kit.zip. Не передавайте ключ в чат или на сервер. Утратив ключ, вы не сможете расшифровать старые копии.

## Что сохранено

VPS шифрует архивы через age в 02:10, 08:10, 14:10, 17:10, 20:10 и 23:10 по Москве. В /var/lib/maxvol-recovery хранится по последней успешной копии за каждую из семи последних дат. Windows забирает доступные копии при входе и в 08:30, 14:30, 18:05 и 23:30 по времени компьютера, пока вы вошли в систему и доступен диск проекта. Старые копии на ПК остаются до ручного удаления.

В архиве находятся файлы приложения на VPS, включая .env, .panel.env, панель, Dockerfile, Compose и службу, отдельно исходники установленного контейнера, статистика и очередь при наличии. Срок восстановления очереди ограничен 24 часами. Файлы читаются последовательно. Копии не включают ОС, историю обновлений, Docker-образы, авторизацию реестра, SSH, cookies YouTube, каталог secrets, аудио и журналы. Понадобятся интернет и доступные зависимости. При добавлении новых рабочих файлов обновите HOST и RUNTIME в snapshot_vps.py и переустановите таймер.

Проверка на ПК в PowerShell из папки проекта. Первая команда забирает готовые архивы и требует доступного VPS. Если сервер потерян, пропустите её.

```powershell
.\venv\Scripts\python.exe .\full_backup.py
Get-Content .\backups\recovery\last-run.json
```

Проверьте status, time и created. При failed или устаревшей дате проверьте задачу MAXVOL-Recovery-Backup в Windows и на сервере выполните `systemctl list-timers maxvol-snapshot.timer` и `journalctl -u maxvol-snapshot.service -n 25`. Для новой копии прямо сейчас на VPS под root выполните `systemctl start maxvol-snapshot.service`, затем повторите выгрузку на ПК.

## 1. Проверьте копию

На новом ПК распакуйте комплект, откройте PowerShell в его папке и выполните `py -3.13 -m venv venv` и `.\venv\Scripts\python.exe -m pip install pyrage==1.4.0`. Верните ключ в исходную папку профиля или укажите файл через `--key "D:\путь\recovery.key"` в обеих командах восстановления.

На исходном ПК из корня проекта выберите последний архив. Для другой копии вручную укажите полный путь в $archive. Проверяйте происхождение файла перед восстановлением.

```powershell
$archive = (Get-ChildItem .\backups\recovery\maxvol-*.zip.age | Sort-Object Name -Descending | Select-Object -First 1).FullName
.\venv\Scripts\python.exe .\restore_maxvol.py $archive
```

Дождитесь MAXVOL archive verified. При ошибке остановитесь и проверьте ключ или выберите предыдущую копию.

## 2. Подготовьте новый сервер

На чистой Ubuntu amd64 подключитесь через `ssh root@NEW_IP`, заменив NEW_IP адресом. Сверьте отпечаток ключа с консолью провайдера перед подтверждением. Установите [Docker Engine и плагин Compose](https://docs.docker.com/engine/install/ubuntu/). Под root выполните команды по очереди. При любой ошибке остановитесь. Каталог /opt/maxvol должен отсутствовать.

```bash
apt-get update
apt-get install -y python3 python3-venv sudo
systemctl enable --now docker
docker compose version
adduser --disabled-password --gecos "" maxvol
usermod -aG docker maxvol
```

На ПК в том же PowerShell замените NEW_IP адресом нового VPS. Скрипт расшифрует файлы в памяти, передаст через SSH и откажется перезаписывать существующую установку.

```powershell
.\venv\Scripts\python.exe .\restore_maxvol.py $archive --target root@NEW_IP
```

## 3. Соберите сохранённую версию

На новом VPS под root выполните по порядку. Каталог .runtime содержит код из контейнера на момент снимка. Не используйте --build при первом запуске Compose.

```bash
cd /opt/maxvol
sudo -u maxvol python3 -m venv .venv
sudo -u maxvol .venv/bin/python -m pip install aiohttp==3.14.4 python-dotenv==1.2.3
sudo -u maxvol .venv/bin/python -c 'import youtube_session as yt; yt.prepare(True)'
sudo -u maxvol docker compose config -q
sudo -u maxvol docker compose pull bgutil
sudo -u maxvol docker build -t maxvol-bot:latest .runtime
```

Запишите состояние один раз в пустой том. Продолжайте только после STATE OK.

```bash
(
  set -e
  for f in usage.json queues.json; do
    if test -f ".state/$f"; then
      sudo -u maxvol docker compose run --rm --no-deps -T --entrypoint sh bot -ec 'umask 077; test ! -e "logs/$1"; cat > "logs/$1"' sh "$f" < ".state/$f"
    fi
  done
  echo "STATE OK"
)
```

## 4. Переключите бота

Если старый сервер работает, сначала остановите на нём панель и бота через `systemctl stop maxvol-panel` и `cd /opt/maxvol && sudo -u maxvol docker compose stop`. Не запускайте две копии с одними токенами. На **новом** VPS выполните команды из /opt/maxvol.

```bash
sudo -u maxvol docker compose up -d --no-build --pull never --wait --wait-timeout 180
sudo -u maxvol docker compose ps
install -m 644 maxvol-panel.service /etc/systemd/system/maxvol-panel.service
systemctl daemon-reload
systemctl enable --now maxvol-panel
systemctl is-active maxvol-panel
```

Проверьте healthy у бота, active у панели, ответ в Telegram и воспроизведение в Discord. Заново загрузите сессию YouTube при необходимости. При смене IP обновите HostName для maxvol и maxvol-panel в %USERPROFILE%\.ssh\config, проверьте вход через ssh maxvol. На исходном ПК с сохранёнными ключами выполните из проекта следующие команды.

```powershell
.\install-panel-key.ps1
.\install-snapshots.ps1
.\venv\Scripts\python.exe .\full_backup.py
```

 Откройте MAXVOL-VPS.cmd. При смене ПК потребуется заново настроить SSH, ключи для выгрузки и задачу через register-snapshots.ps1. Сохраните старый ключ расшифровки для старых архивов.
