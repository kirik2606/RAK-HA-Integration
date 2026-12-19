# API v1 — контракт серверных релизов 1.0.x для Android 4.7.0

**Контракт серверных версий 1.0.0–1.0.6. С 1.0.4 добавлены операции динамического конструктора; существующие операции сохраняют прежнюю семантику.** Формат прежних запросов, QR и proof сохранён; дополнительные поля/операции описаны ниже. С 1.0.2 административное сопряжение в HA допускает прямой HTTP в доверенной LAN; мобильный транспорт и API без изменений. При HTTP браузерный QR и сессия не зашифрованы; HTTPS предпочтителен. Использовать опубликованный тег соответствующего релиза, а не планируемые имена из архитектурного API.md. Тестовые клиенты: research/android и research/lab; основной Android не изменяется.

## Транспорт и идентичность

- Адрес из QR — origin без пути/учётных данных. Endpoint `/api/rak_ha/v1/connect`. HTTPS → WSS с обычной проверкой внешнего сертификата; HTTP → WS только на локальном прямом соединении. Без редиректов, cookies, Origin, HA Authorization, query string или произвольного URL. Не заменять HTTPS на HTTP при ошибке TLS.
- Внутри бинарного WebSocket — TLS 1.3 (SSLEngine). TLS-записи могут быть разбиты на кадры до 16384 байт; WebSocket не является границей TLS-записи. Внутренний сертификат самоподписанный, SAN DNS rak-ha.internal, CA:false, точное DER SubjectPublicKeyInfo P-256 совпадает с QR. Проверять срок и подпись. QR SPKI — доверенный ключ, не сертификат конкретного выпуска. Никаких прикладных байтов до завершения проверенного TLS.
- После handshake: 4 байта unsigned big-endian длины, затем JSON UTF-8. 1–8192 байта запроса, до 65536 байт ответа. Один запрос за раз, id целый 1–2147483647 строго возрастает внутри соединения. Никаких повторов мутаций. Ответ success: `{"id":1,"ok":true,"result":{...}}`; отказ: `{"id":1,"ok":false,"error":"forbidden"}`. malformed/duplicate/replayed id может закрыть канал.
- До 64 запросов на соединение и до 300 секунд работы endpoint; TLS I/O ограничен 10 сек. Отдельная proof-сессия 900 сек, но соединение заканчивается раньше. После закрытия — новое соединение, новый proof; для подписок новый снимок. Не применять автоматический повтор команды. При адаптации основного приложения отдельно проверить виджеты и reconnect.
- `server.info` возвращает `api_version:1` и `server_id`. Сверить с сохранённой парой после проверки SPKI, до передачи invitation или proof. Не переносить сопряжение на другую идентичность.

## QR, proof и вход

С 1.0.1 после подтверждения нового телефона выдаются все существующие 12 прав RAK HA для выбранного автомобиля; прежние телефоны сохраняют свои права. Клиент всегда читает capabilities и учитывает последующий отзыв. QR v1: pairing_version=1, server_id (UUID), server_public_key (base64url без padding DER SPKI), local_url, external_url (может быть пуст), invitation_id (UUID), invitation (одноразовый секрет), expires_at (UTC ISO). 5 минут, финальное подтверждение кода администратором в HA. QR не логировать, не сохранять invitation после использования.

Создать P-256 signing key в Android Keystore. Формат подписи ECDSA SHA-256, ASN.1 DER (не raw r||s), base64url без padding. Приватный ключ не экспортировать. Переподключение не создаёт новый ключ.

1. `pair.begin`: invitation_id, invitation, public_key (SPKI). Ответ challenge, channel. Подписываем ASCII compact JSON-массив (без пробелов):
   `["RAK-HA-pairing-lab-v1",server_id,invitation_id,challenge,channel,base64url(SHA256(public_DER))]`.
2. `pair.prove`: invitation_id, signature. Ответ code, client_id, approval_required=true. Сохранить только server_id, SPKI, client_id, адреса и ссылку на ключ; дождаться явного подтверждения в HA. До approval вход запрещён.
3. `auth.challenge`: client_id. Ответ server_id, client_id, connection_id, nonce. Подписать ASCII compact JSON:
   `["RAK-HA-auth-lab-v1",server_id,client_id,connection_id,nonce]`.
4. `auth.prove`: signature. Ответ authenticated=true, expires_in=900. challenge 30 сек, proof одноразовый, сессия привязана к соединению и поколению HA config entry. Права проверяются при каждом запросе.
5. `capabilities` — permissions и доступность чтения, событий, истории, координат, ручных команд, управления сценариями. commands_available не означает автономное разрешение; scenarios_available сообщает наличие разрешённого серверного пути автономного исполнения (не выполнение условий или гарантию отправки). Закрыть `session.close`.

Точные строковые метки transcript намеренно содержат lab-v1 в текущем коде. Не переименовывать их на стороне Android. Метки сохранены в 1.0.0 для совместимости; изменение требует новой версии протокола.

## Закрытые операции

| op | Поля кроме id, op | Право |
|---|---|---|
| server.info | — | TLS |
| pair.begin | invitation_id, invitation, public_key | Приглашение |
| pair.prove | invitation_id, signature | Одноразовый proof |
| auth.challenge | client_id | TLS |
| auth.prove | signature | Proof |
| capabilities | — | Сессия |
| vehicle.state | — | vehicle.read |
| vehicle.state_extended | — | vehicle.read (только HTTPS v2; дополнительные геополя требуют vehicle.location) |
| vehicle.location | — | vehicle.location |
| vehicle.history | field, start, end | vehicle.history; для location дополнительно vehicle.location |
| vehicle.subscribe | scope (state/location) | vehicle.events и право соответствующего чтения |
| vehicle.events | — | Действующая подписка |
| vehicle.unsubscribe | — | Закрытие подписки |
| command.check | action | command.<action> |
| command.prepare | action | command.<action> |
| command.execute | offer_id, confirm (boolean) | Одноразовое подтверждение и действующее право команды |
| command.status | action, attempt_id | command.<action> |
| scenario.results | before (UUID или пустая строка) | scenario.read |
| scenario.list | — | scenario.read и HA grant |
| scenario.get | scenario_id | scenario.read и HA grant |
| scenario.create | spec (object) | scenario.create и HA grant |
| scenario.copy | scenario_id, name | scenario.read + scenario.create и HA grant |
| scenario.delete | scenario_id, confirm (boolean) | scenario.delete и HA grant |
| scenario.disable | scenario_id | scenario.control и HA grant |
| scenario.enable | scenario_id | scenario.control и HA grant |
| scenario.schema | — | scenario.create или scenario.read и HA grant |
| scenario.create_dynamic | spec (object) | scenario.create и HA grant; для охраны также command соответствующего действия |
| scenario.get_dynamic | scenario_id | scenario.read и HA grant |
| scenario.copy_dynamic | scenario_id, name | scenario.read + scenario.create и HA grant; для охраны также command соответствующего действия |
| scenario.enable_dynamic | scenario_id | scenario.control и HA grant; для охраны также command соответствующего действия |
| session.close | — | Закрытие |

Никаких произвольных entity_id, HA services, YAML, шаблонов, выбора автомобиля или обновления существующей автоматизации.

## Данные и результаты

`vehicle.state/location`: fields (словарь логических ключей) и safety_evidence_available. Поле: value (число/boolean/строка/null; строка только для соответствующих полей), unit, quality (unavailable, unknown, invalid, unverified; valid только при доказанном качестве), ha_observed_at, vehicle_measured_at (null у текущего источника). HA timestamp не означает физическую свежесть. Геополя отдельны. История — один ключ, timezone-aware UTC/ISO, диапазон до 31 дня, 200 точек; next_start может быть null даже при truncated=true (например, равные timestamps). Не выдавать архив за полную историю автомобиля. События — snapshot/sequence=0, затем `vehicle.events` (delta/idle), максимум ожидания 3 сек, изменения объединяются, не обещается полная доставка всех промежуточных значений.

Для Prizrak 1.0.3 на HA 2026.12, если у точно привязанного числового датчика отсутствует unit_of_measurement, только в API чтения/истории/событий используется объявленная источником нативная единица. Значение остаётся unverified, vehicle_measured_at=null; неизвестные значения и неожиданные единицы не принимаются. До 1.0.2 включительно нативные числовые условия не используют этот fallback. С 1.0.3 разрешены отсутствующие единицы у известных числовых полей сценариев; явные несовместимые единицы отклоняются. Независимый строгий снимок для безопасности автоматических действий остаётся без fallback.

Ручные команды: action ∈ guard_on, guard_off, start, stop. `command.check` сообщает available/reason/execution_available; `command.prepare` выдаёт offer_id, action, expires_in=30. Только после явного действия и PIN/биометрии Android отправляет `command.execute` с confirm=true. Сервер не утверждает, что confirm является криптографическим доказательством биометрии. Результат attempt_id/status. sent = штатный HA вызов завершился, не факт физического выполнения. unknown = не повторять; если ID известен, запросить status. При обрыве до получения ID не выполнять повторную отправку; обновить состояние и сообщить неопределённость. Предложение привязано к соединению, не переносится между адресами. Никакой автокоманды через этот API.

Сценарий spec: name, trigger, conditions (null или дерево), action=start/stop. Триггеры time (at HH:MM, weekdays 0=Пн…6=Вс), interval (minutes 5..1440, start/end HH:MM, weekdays), transition (field, from/to boolean, hold_seconds), threshold (field, direction above/below, value, hold_seconds). Условия: group=and/or + children или field/operator/value. Нативный компилятор поддерживает только однозначно представимые значения; numeric eq/ne/ge/le пока не компилируются. Копирование только поддерживаемой модели с новым UUID и выключенным состоянием. Сценарий хранится/редактируется в HA. `scenario_management_available` сообщает доступ к управлению, не доступность исполнения. В 1.0.0 grant связан с выдавшей административной сессией HA. В 1.0.1 интеграция автоматически использует собственную локальную системную учётную запись HA с административной ролью, независимую от браузерной сессии. В приватном Store хранится только ссылка на HA system credential, а не токен. Каждый запрос проверяет действительность системной авторизации, принадлежность и индивидуальное право телефона. Для новой установки общий флаг автономного исполнения разрешён; ранее сохранённое состояние не меняется. На телефоне нет административного токена или общего HA API. Требуется существующий loopback-доступ к HA HTTP или HTTPS; прямой HTTPS проверяется по настроенному в HA сертификату, без downgrade. Штатный enable/disable меняет только состояние автоматизации HA; execution_available сообщает, что сценарий включён, поддерживается, имеет действующее автономное разрешение и доступную штатную кнопку. Это не результат проверки текущих условий, не разрешение на немедленную команду и не гарантия фактической отправки. Новый объект создаётся без initial_state, выключается штатным turn_off и только после проверки off становится активной записью принадлежности. До подтверждения принадлежности исполнение запрещено. Ранее созданные объекты с initial_state требуют правки непосредственно в HA перед включением через приложение. Неподтверждённое физически значение скорости используется только как наблюдение HA; ненулевая, недопустимая или отсутствующая скорость блокирует автоматическую команду.

## Ошибки, переключение адресов

Текущая реализация возвращает forbidden (право/proof/некорректное значение) или unavailable (нет binding/store/provider), а при некорректной форме запроса закрывает соединение. HTTP 400/403/429/503 до TLS — отказ endpoint, не разрешение на обход проверки сертификата. Смена адреса только при транспортной недоступности; ошибки identity/TLS/auth/API не повод fallback. При uncertain mutation не повторять; перечитать состояние/список. Не выводить секреты или ключи в лог, скриншот, URL, crash report.

## Уточнение исполнения на сервере
Внутренняя реализация native start теперь использует наблюдаемую скорость без обязательного физического timestamp, с обязательным veto при движении/неизвестности/отсутствии связи и проверкой RPM/зажигания. HA сам запускает автоматизацию; телефон не вызывает защищённый action. Capability отражает доступность соответствующего пути; публикация требует успешного комплексного CI. Stop вызывает только штатную отмену автозапуска с четырьмя обязательными условиями HA и повторной проверкой состояния; владелец подтвердил защиту команды на стороне сигнализации, физическое поведение не испытывалось. Достоверность физической остановки не обещается.

## Дополнительные поля чтения (1.0.2)
API v1 и QR v1 сохраняются. `vehicle.state` может дополнительно вернуть 13 полей Prizrak 1.0.3; старые клиенты игнорируют неизвестные ключи. Для нового Android: `serial_no`, `sim_vendor`, `driver_seat_heating`, `front_pass_seat_heating`, `rear_left_seat_heating`, `rear_right_seat_heating`, `front_window_heating`, `rear_window_heating`, `mirror_heating`, `wheel_heating` имеют строковое значение (или null), не преобразовывать произвольно в boolean. `last_update` и `last_device_exchange_time` — ISO 8601 UTC либо null, это отдельные датчики источника, не доказательство свежести остальных полей. `sim_balance` — число или null, валюта источником не объявлена. Unit этих 13 полей null. Права чтения, событий и истории действуют как для других полей state. Не выводить serial_no в журналы/аналитику. Все поля read-only; не добавлять автоматические действия или кнопки управления обогревами. Качество unverified, unknown, unavailable или invalid как у остальных полей. Подписка и история используют те же типы; не строить числовой график для текстовых значений. Android 4.7.0 должен дополнительно научиться показывать новые ключи; существующие 28 полей не изменены.

## Динамические сценарии 1.0.4
`capabilities.scenario_schema_version=1` сообщает поддержку нового каталога; см. [SCENARIO_SCHEMA_V1.md](SCENARIO_SCHEMA_V1.md). Старые операции create/get/copy/enable сохраняют поддержку start/stop; для новых действий используйте *_dynamic. list/delete/disable/results общие. Новые сценарии выключены. Прежние пары и права не меняются. Отдельная запись в журнал как действие отсутствует; журнал исполнения сохраняется.

## Уточнение мобильного допуска 1.0.5
Клиент по-прежнему формирует чистый WebSocket URL и не передаёт cookies/query. Сервер игнорирует эти неиспользуемые данные; обычный GET возвращает 400 WebSocket upgrade required. Прямой LAN peer в широкой trusted_proxies подсети допускается мобильным маршрутом при совпадении socket и remote без forwarding, но точные proxy-адреса без forwarding не допускаются. Административный контекст, внешний HTTPS, проверка HA proxy headers и весь внутренний криптографический протокол не меняются. Точное состояние сети владельца неизвестно.

## Диагностика 1.0.6
Настройки HA «Скачать логи» выгружают ограниченный JSON-журнал соединений через отдельный штатно аутентифицированный администраторский HTTP маршрут, не через мобильный API. Формат API v1 и политика допуска неизменны. Буфер не сохраняется при перезапуске; IP, URL, идентификаторы, секреты и payload не пишутся. См. RELEASE_1.0.6.md.

## Уточнение семантики меток времени HTTPS v2 (2.0.1rc3)

Для RAK Car в live `vehicle.state`, `vehicle.location`, `vehicle.state_extended` и `vehicle.subscribe/events` `ha_observed_at` — проверенная локальная метка получения конкретного поля (`field_observed_at` источника), а не время последней публикации HA. Некорректная, отсутствующая или будущая метка не даёт актуального значения и передаётся как null. Допустимая старая метка может сопровождать unavailable/null; она не подтверждает свежесть. Изменение посторонних атрибутов HA не создаёт новое наблюдение. Истечение свежести отражается даже без нового события HA. `vehicle_measured_at` остаётся null. Для служебных display-only `serial_no`, `last_update`, `last_device_exchange_time`, Prizrak и Recorder history время остаётся прежним (HA state-change/publication time); история по-прежнему строго упорядочена и пагинируется по HA времени. Формат и права операций не изменены.

## Дополнительные наблюдения RAK Car

В текущих показаниях `vehicle_measured_at` передаётся только для
валидированного поля RAK Car с явной меткой измерения от источника. Она не
заменяет `ha_observed_at`, не добавляется к истории, не изменяет качество поля
и не означает независимую проверку физического состояния. Если источник не
передал допустимую метку, значение по-прежнему `null`.

У привязанного источника StarLine `remote_start` отражает состояние именно
автозапуска, не работу двигателя. Ключ остаётся при недоступном значении;
не заменять его RPM. При наличии зарегистрированного `fuel_percent` RAK Car
передаётся процент 0–100 отдельно от `fuel_level` в литрах. Новые поля только
для чтения, старые клиенты неизвестные ключи игнорируют.

## Независимые поля автозапуска (2.0.7)

Добавочные поля только для отображения в `vehicle.state`, `vehicle.state_extended`
и подписке `scope=state`. Они не расширяют каталог сценариев, допуск команд,
строгий снимок, историю или геоданные. `ignition` и `engine_running` остаются
отдельными и не являются доказательством сессии автозапуска. Для точно
зарегистрированной сущности RAK Car шлюз возвращает:

- `remote_start_session`, `program_neutral`: boolean или null; программная
  нейтраль не равна готовности двигателя к запуску.
- `remote_start_remaining_seconds`: целое 0–86400, unit `s`, или null.
- `remote_start_remaining_minutes`: целое 0–1440, unit `min`, приблизительная
  оценка источника или null. Шлюз не преобразует минуты в точный дедлайн.
- `remote_start_until`: абсолютный срок источника в ISO UTC или null;
  шлюз его не вычисляет. Достижение дедлайна не подтверждает остановку.
- `remote_start_readiness`: `ready`, `blocked` или null (включая явно неизвестную
  готовность). `remote_start_reason`: только нормализованный код
  `program_neutral_required`, `provider_disabled` или
  `engine_start_not_configured`, если он действительно предоставлен источником.

Все типы в стандартном конверте полей. `ha_observed_at` — время получения
именно этого значения, а не публикации в HA. Без отдельной проверенной метки
замера `vehicle_measured_at=null`; неизменная метка состояния не считается
временем измерения счётчика. Известное устаревшее показание новых полей
остаётся `quality=stale`, не пригодно для активного счётчика или разрешения
команды. Зарегистрированное недоступное поле остаётся с null; отсутствующий
ключ означает, что текущая связка пока не предоставляет это поле. Изменение
точной записи реестра требует новой подписки. Старый `remote_start`
по-прежнему присутствует только для ранее поддержанного источника StarLine;
новый Android использует `remote_start_session`, если ключ представлен, в
том числе с null. Старые клиенты игнорируют новые ключи. Ключи и права
операций HTTPS v2 не меняются.
