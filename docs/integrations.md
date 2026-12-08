# Интеграции

Панель обращается к провайдерам с сервера и отдаёт браузеру аудио из своего хранилища. Подтверждённые заявки всех студий обрабатываются последовательно. Настройки подключения, сохранённые администратором, имеют приоритет над окружением. [Пример окружения](../.env.example)

## OpenRouter

Черновики и проверка слов используют `POST /chat/completions` с `response_format.type=json_schema`, `strict: true` и `provider.require_parameters: true`. В ответе для черновика модель возвращает описание стиля, BPM, размер, текст, режим инструментала и явно запрошенную длительность. Язык вокала панель определяет по тексту.

Для обеих операций используется `OPENROUTER_API_KEY`. Модели и глубина рассуждения задаются независимо. Для черновиков это `OPENROUTER_MODEL` и `OPENROUTER_REASONING_EFFORT`, а для проверки слов — `OPENROUTER_REVIEW_MODEL` и `OPENROUTER_REVIEW_REASONING_EFFORT`. Встроенные настройки проверки — `particle-ai/particle-1` и `low`. Для проверяющей модели без параметра рассуждения выберите `none`.

## ACE-Step

- `ACE_API_URL` указывает на standalone REST API. Панель отправляет `ACE_API_KEY` в заголовке `Authorization: Bearer …`.
- `POST /release_task` принимает описание стиля, слова, BPM, размер и язык, а также `thinking: true`, `use_cot_caption: false`, `batch_size: 1` и `audio_format: "flac"`. Для инструментала используются `lyrics: "[Instrumental]"`, `vocal_language: "unknown"` и `use_cot_language: false`. Поле `audio_duration` отправляется для явно заданной длительности. Запрос с референсом использует `multipart/form-data` и поле `reference_audio`.
- `POST /query_result` принимает `task_id_list`. Элемент `data` содержит статус `0` (в работе), `1` (готово) или `2` (ошибка) и строку `result` с JSON. После готовности панель скачивает файл по относительному пути `/v1/audio` с тем же ключом и кодирует MP3 в 320 кбит/с.
- При превышении трёх минут панель сообщает о тайм-ауте. Следующая заявка ждёт окончания предыдущей или подтверждения, что генератор свободен. [Снимок OpenAPI](ace-openapi.json)

## YuE2

- `YUE_API_URL` указывает на audio.cpp в доверенной сети. Проверка доступности использует `GET /health` и `GET /v1/models` с поиском модели `yue2`. API YuE2 работает без аутентификации.
- Синхронный `POST /v1/tasks/run` отправляет `model: "yue2"`, текст, seed и `request.options`. Опции включают стиль со словесной подсказкой темпа, `cot: "full"`, `guidance_scale` и `num_inference_steps`. Последние два параметра настраиваются через `YUE_GUIDANCE_SCALE` и `YUE_NUM_INFERENCE_STEPS`.
- `request.options.stop_after: "abc"` запрашивает только партитуру. `request.options.abc` передаёт готовую партитуру для рендера. Ответ с треком содержит WAV в base64. Панель сохраняет его как FLAC, а партитуру — как ABC.
- При неопределённом исходе отправленного запроса панель приостанавливает очередь до проверки генератора администратором.

Условия использования весов и монетизации треков описаны авторами модели. [Лицензия YuE2](https://github.com/multimodal-art-projection/YuE#license)

## ACE-Step через Runware

- По умолчанию используются `RUNWARE_API_URL=https://api.runware.ai/v1` и `RUNWARE_MODEL=runware:ace-step@v1.5-xl-turbo`. Ключ привязан к протоколу, хосту и порту API. Для проверки статуса достаточно локальной конфигурации.
- Панель отправляет один запрос с ключом `RUNWARE_API_KEY` и массивом с одной задачей `audioInference`. Задача содержит UUIDv4, стиль, длительность, формат FLAC, `includeCost: true` и настройки вокала, BPM и размера. Результат выбирается по `taskUUID`. Идентификатор аудио, seed, стоимость и приватная ссылка обрабатываются на сервере.
- Каждая заявка на генерацию отправляется один раз. Тайм-аут запроса — 150 секунд. Скачивание начинается через 15 секунд после ответа. При HTTP 404, HTTP 5xx, сетевом сбое или неполном FLAC запрос файла повторяется через 10 секунд в пределах трёх минут с момента ответа.
- Стоимость генерации видна в истории студии. Администратор также видит прогноз доступных минут. Для прогноза баланс делится на среднюю цену минуты, рассчитанную по суммарной стоимости и фактической длительности готовых треков.


## Заявки зрителей

Владелец студии подключает интеграции на вкладках **Twitch** и **Streamer.bot** окна **Настройки**. Новые события появляются на вкладке **Заявки зрителей** рядом с **Новой заявкой**. Карточки выводятся по шесть на страницу, а счётчик на вкладке показывает число заявок на модерации на всех страницах.

В карточке видны источник, автор, текст, время, баллы или сумма доната. Изменение сохраняет исходное описание в карточке. **Принять** создаёт черновик через OpenRouter. Генерация начинается по кнопке **Подтвердить и в очередь** в редакторе.

Обработка событий и решения стримера сохраняются в SQLite. Повтор события под тем же ID открывает ту же заявку. При закрытом или неудачном черновике можно повторить подготовку или отклонить заявку. Отклонение заявки на донат влияет на заказ песни, расчёты остаются у донатного сервиса.

### Twitch Channel Points

1. Зарегистрируйте конфиденциальное приложение в Twitch Developer Console. В OAuth Redirect URLs укажите `https://ВАШ-ДОМЕН/integrations/twitch/callback`. Заполните в `.env` переменные `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET` и `TWITCH_PUBLIC_URL`. Для EventSub адрес панели должен быть доступен извне по HTTPS на порту 443 с публичным IPv4. Открывайте настройки по этому же адресу. [Авторизация Twitch](https://dev.twitch.tv/docs/authentication/getting-tokens-oauth/), [EventSub webhooks](https://dev.twitch.tv/docs/eventsub/handling-webhook-events/)
2. Откройте **Настройки → Twitch**, нажмите **Подключить Twitch** и авторизуйте аккаунт канала. После авторизации панель откроет ту же вкладку. Панель запрашивает `channel:manage:redemptions`. OAuth-токены и секрет EventSub шифруются ключом на томе данных панели.
3. Создайте награду через панель. Доступны название, описание, цена, фон, кулдаун, лимиты на эфир и зрителя, переключатель и пауза. При покупке зритель вводит описание трека. Панель создаёт награду с выключенным приёмом покупок и включает её после подтверждения подписок. Иконку можно изменить в **Creator Dashboard → Viewer Rewards → Channel Points → Manage Rewards**, затем нажать **Обновить** в панели. Helix отдаёт ссылку на изображение награды для предпросмотра. [API наград](https://dev.twitch.tv/docs/api/reference/channel-points), [кабинет автора](https://help.twitch.tv/s/article/channel-points-guide?language=en_US)

Панель принимает подписанные события использования награды и изменения её статуса. Для восстановления после перезапуска или разрыва связи она сверяет заявки с Helix. После отказа отправляет `CANCELED` для возврата баллов. После готовности трека отправляет `FULFILLED`. При ошибке генерации погашение доступно для повторной попытки или отказа. Если модератор вернул баллы на Twitch, панель учитывает это при подтверждении черновика и снимает задачу, пока она ждёт в очереди. При отключении Twitch панель ставит награду на паузу. Открытые погашения можно закрыть в Twitch. [Статусы погашений](https://dev.twitch.tv/docs/api/reference/channel-points#update-redemption-status)

Баллы канала доступны после подключения монетизации. Если Helix возвращает `403` при создании награды, проверьте доступ канала и разрешение приложения. Справочник Helix по-прежнему указывает ограничение Affiliate или Partner для этого ответа. [Доступность баллов канала](https://blog.twitch.tv/en/2026/05/13/monetization-for-all), [ответы Helix](https://dev.twitch.tv/docs/api/reference/channel-points#create-custom-rewards)

### Streamer.bot и MiniChat

1. В панели откройте **Настройки → Streamer.bot** и нажмите **Скачать Action**. В Streamer.bot откройте **Import**, вставьте содержимое файла и импортируйте **MusicGen - Send Song Request**. Для ручной установки добавьте в свой Action **Core → C# → Execute C# Code**, вставьте **Исходник C#**, нажмите **Find Refs** и **Save and Compile**. [Импорт Action](https://docs.streamer.bot/guide/core/import-export), [Execute C# Code](https://docs.streamer.bot/api/sub-actions/core/csharp/execute-csharp-code)
2. В глобальных переменных Streamer.bot сохраните адрес из панели как строку `musicgenEndpoint` и ключ студии как строку `musicgenKey`. Используйте постоянные переменные. При замене ключа обновите `musicgenKey`. [Глобальные переменные](https://docs.streamer.bot/guide/core/variables)
3. Для чата привяжите Action к **Command Triggered** для команды `!песня`. Если команда проходит через MiniChat, сохраните настройки команд в Streamer.bot. Аргумент `rawInput` содержит описание после команды. При настройке через отдельный Action передайте `%rawInput%` как `musicgenDescription` и вызовите **MusicGen - Send Song Request** через **Run Action**. [Команды MiniChat](https://docs.play-code.ru/minichat/instructions/obrabotka-komand), [Run Action](https://docs.streamer.bot/api/sub-actions/core/actions/run-action)
4. Для донатов привяжите Action к подходящему `Donation`-триггеру MiniChat. По умолчанию он берёт комментарий из `message` и ожидает `!песня <описание>` в начале. Для отдельного триггера заказов можно передать весь комментарий в `musicgenDescription`. Имена аргументов конкретного события можно проверить в **Action Queues → Action History → Inspect Variables**. [События MiniChat](https://docs.play-code.ru/minichat/quickstart/skachat-versii), [аргументы Streamer.bot](https://docs.streamer.bot/guide/core/variables)

Пользовательский триггер может задать `musicgenText` (полная строка с командой) или `musicgenDescription` (готовое описание), а также `musicgenSource`, `musicgenEventType` (`chat`, `donation` или `custom`), `musicgenEventId`, `musicgenAuthor`, `musicgenAmount` и `musicgenCurrency`. Если источник передаёт стабильный ID доната или сообщения, используйте его в `musicgenEventId`. Action сохраняет ID на время повтора отправки.

При ошибке `Unable to locate reference` для `System.Net.Http.dll` добавьте в существующий Action новый **Execute C# Code**. Вставьте обновлённый **Исходник C#**, нажмите **Find Refs** и **Save and Compile**, затем отключите старый C#-шаг. Запустите тестовый триггер и найдите строку `MusicGen: панель ответила HTTP 201.` в журнале бота. [Ссылки на сборки и журнал компиляции](https://docs.streamer.bot/api/csharp/guide/debugging)

Для другого клиента используйте `POST /api/integrations/streamerbot/events` с заголовком `Authorization: Bearer <ключ студии>`. Передайте JSON с полями `event_id`, `event_type`, `source`, `text` и при наличии `author`, `amount` (строка) и `currency` (код из трёх букв). Ответ `201` означает новую заявку, `200` с `status=duplicate` — повторное событие, `200` с `status=ignored` — обычное сообщение. Команда с пустым описанием возвращает `422`.

### Проверка Twitch без аккаунта канала

На Linux установите [Twitch CLI](https://dev.twitch.tv/docs/cli/) и запустите проверки с явным путём к его бинарнику.

```sh
TWITCH_CLI_BIN=/path/to/linux/twitch .venv/bin/python -m pytest -q tests/test_twitch_cli.py
```

Сценарии запускают временный сервер панели и проверяют подписанные `verify-subscription`, `event trigger` и повторную доставку через `event retrigger`. Для вызовов управления наградами и погашениями поднимается локальный `mock-api` с синтетическим каналом. OAuth-редирект и регистрация подписок проверяются в `tests/test_twitch.py` на тестовых ответах. Для проверки реальной привязки потребуются зарегистрированное приложение и канал с доступом к наградам. [Тестовые события Twitch CLI](https://dev.twitch.tv/docs/cli/event-command), [локальный mock API](https://dev.twitch.tv/docs/cli/mock-api-command/)
