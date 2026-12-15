# HTTP API ВО, версия 1

`GET /vp_api.php?api_action=<метод>` возвращает JSON:

```json
{"success":true,"api_version":1,"result":{"items":[],"total":0,"offset":0,"limit":100,"next_offset":null}}
```

Ошибки: `success=false`, `error` без HTML/служебных данных, HTTP 400/403/404/500.
Административный AJAX сохраняет штатный формат ответа сайта: `table`, `errors`,
`totalCount`, `processId` и т.д. Поиск сохраняет свой `result` и `foundArr`.
Ответы не кэшируются. CORS для посторонних origin не включён.

| Метод | Параметры |
|---|---|
| `archives` | `limit`, `offset` |
| `funds` | `id` архива, `limit`, `offset` |
| `inventories` | `id` фонда, `limit`, `offset` |
| `cases` | `id` описи, `full_fields=0/1`, `original=0/1`, `limit`, `offset` |
| `projects` | `limit`, `offset` |
| `documents` | `id` проекта, `sort=cipher/title/dates`, `dir=asc/desc`, `limit`, `offset` |
| `records` | `id` документа, `limit`, `offset` |
| `document_schema` | `id` документа |
| `session` | Нет; возвращает статус входа и `csrf` |

Списки и поля соответствуют публичным страницам с учётом текущего пользователя.
Идентификаторы локальны для выбранного экземпляра ВО.
Для внутренних описей (`invNumerationMode=4`) поля `caseDocTitle_transRu`,
`caseDocRemark`, `caseDocRemark_transRu` настраиваются через `configure_fields`,
передаются штатным CRUD/импортом и отображаются `list_cases` вместе с другими
полями документа. `full_fields=true` использует полную таблицу описи.
Публичный список дел и AJAX-поиск по делам по умолчанию подставляют русский перевод
в каждое поле отдельно и используют оригинал при пустом переводе.
`original=1` выбирает только исходные поля, `original=0` явно выбирает русский режим.
`docDataType` — вид документа сайта; `dtid`/ID в `document_schema` — конкретный тип
данных внутри документа; `type_id` — тип поля:
0 текст, 1 многострочный, 2 число, 3 автоинкремент, 4 дата,
5 свободная дата, 6 флажок, 7 форматированный текст.

## Сессия

Сначала вызовите `session`, сохраните `VOMCPSESSID` и `csrf`.
Затем `POST ?api_action=login` без тела с заголовками `X-VO-API-Key: <ключ MCP>`
и `X-VO-CSRF: <csrf>`. Ключ выпускается в профиле ВО. После входа сохраняйте
обновлённые cookie и `csrf`. Старые ключи и выданные с ними сессии отзываются при пересоздании.
Для выхода: `POST ?api_action=logout` с тем же заголовком.
Ключ не передаётся в URL или аргументах MCP. User-Agent клиента: `VelikieOpisiMCP/0.1.0`.
Поиск и списки применяют ACL учётной записи. Скрытые ячейки и защищённые по датам
записи остаются скрыты, данные пользователей и ключи недоступны в закрытых командах.

## Просмотр образов описи

`POST ?api_action=inventory_images` с `X-VO-CSRF` и JSON-телом, например
`{"inventory_id":4761,"positions":[1,2],"size":"readable"}`.
Передайте либо `positions`, либо `image_ids` с 1–3 уникальными положительными числами.
Позиции соответствуют порядку полной галереи сайта, включая скрытые от набора листы.
`size` допускает `thumbnail` (480 пикселей, по умолчанию) или `readable` (2400 пикселей).
Требуется вход и доступ к полной галерее и выбранным файлам.

`result.images` возвращает листы в порядке запроса. Для каждого элемента доступны
`image_id`, `file_id`, `position`, `typing_index`, `sortid`, `hidden_from_typing`,
`original_name`, `original_region`, `partition`, `width`, `height`, `mime_type` и
`image_base64` с кадрированным и повёрнутым JPEG.

## Штатный AJAX

### Распознавание ИИ

Авторизованные запросы `api_action=ajax` используют `X-VO-CSRF` и обработчики сайта:

- `oper=recognitionOverview`: `mode`, `query`, `excludeQuery`, переключатели
  `showGlobal`, `showPrivate`, `showActive`, `showInactive`, `showMine` (`0` или `1`),
  `start`, `limit` (1–500).
- `oper=aiRecognition&action=list`: `all` (учитывается для `isAdmin`),
  `objectDid` вместе с `objectDtype` (0 или 1), `query`, `start`, `limit` (1–500).
- `oper=aiRecognition&action=detail&id=…`: статус и счётчики запуска.
- `oper=aiRecognition&action=resultjson&id=…`: `src=ai` или `src=rod`, `start`,
  `limit` (1–100). Ответ содержит `sheets`, `total_sheets`, `next_offset`.

`POST ?api_action=recognition_result_update&action=preview_insert` проверяет дополнение
завершённого табличного распознавания. Тело содержит `recognition_id`, `revision`,
`image_id`, `records` с объектами `{dtid, fields, parent?}` и переключатель `publish`
(по умолчанию false). `parent` обязателен для дерева и принимает `null` или координаты
`[image_id, row_index]`. `action=insert` принимает то же тело с `preview_token`,
действующим 15 минут в той же сессии. При `publish=true` возвращаются
`published_record_ids` только добавленных записей. Повтор той же подтверждённой
операции возвращает сохранённую квитанцию или отказ по ревизии.

### Сборка описей по предпросмотру

`POST ?api_action=inventory_assembly&action=preview` с `X-VO-CSRF`:
параметры формы `inventory_id`, `operation=inspect/move/merge/trash_empty/trash_images/reorder`,
для переноса `target_inventory_id`, для выбора/порядка `image_ids` как JSON-массив чисел.
`inspect` поддерживает `limit` (1–500), `offset`. Требуются вход, принятие обязательных
документов и права куратора каждого объекта. Назначение — существующая опись того же фонда.
Предпросмотр возвращает `source`, `target`, `affected`, `expanded_image_ids`, `blockers`,
`preview_token` (если нет препятствий). Тексты OCR не выдаются; наличие слоёв учитывается.

`POST ?api_action=inventory_assembly&action=apply&operation=...&preview_token=...`:
JSON-тело — `[]` для `move/merge`, `[{"id": INVENTORY_ID}]` для `trash_empty`,
`[{"id": IMAGE_ID}, ...]` для `trash_images`,
`[{"id": IMAGE_ID, "sortid": 1}, ...]` для `reorder`.
Для образов документа обе стадии `trash_images` принимают `dtype=1` и `document_id`
вместо `inventory_id`. Предпросмотр показывает точный список в `affected.images`,
какие исходники уйдут в корзину, какие сохранятся, и число оставшихся образов
в галерее и для набора. Задания, привязанные дела/записи и OCR на выбранных образах
блокируют операцию. Старое распознавание с неизвестным составом листов требует ручной проверки.
Строки должны точно соответствовать сохранённому плану. Ключ привязан к сессии,
действует 15 минут, расходуется до вызова штатного обработчика и не допускает повтора.
Изменившиеся данные требуют нового предпросмотра. После ошибки связи не повторяйте
операцию вслепую. Ответ сохраняет поля исходной AJAX-операции внутри `result`.

Используются исходные `docManage/moveImagesToAnotherDoc`, `mergeIntoAnotherDoc`,
`crudFiles/u/d`, `crudInventoryList/d`. Прямой доступ к этим разрушительным действиям
через `api_action=ajax` не расширяется: требуется защищённый план сборки.
Глобальный OCR переносит общий обработчик сайта, включая ручные действия и документы.
Частичный перенос при ИИ-истории пока блокируется; полное слияние сохраняет всю историю.
Слияние не заменяет аннотацию и справку назначения. Их нужно сохранить обычным
`crudInventoryList/u` до удаления карточки-источника, затем переименовать итоговую.

`POST ?api_action=ajax&oper=<операция>` с `X-VO-CSRF` передаёт исходный запрос
в `ajax_call()` модуля ВО. JSON-массив CRUD остаётся исходным `php://input`;
файлы передаются multipart, без промежуточной записи в другую БД.

Открыт поиск `find` со всеми публичными режимами. Закрытые межсерверные параметры
`rawRows`, `rawToken`, `mergeDebug` запрещены.

После входа разрешены:

- `crudArchiveList`, `crudFundList`, `crudInventoryList`, `crudCaseList`,
  `crudProjectList`, `crudDocumentList`, `crudDocumentType`, `crudDocumentConfig`,
  `crudDocumentRecordList`, `crudFiles` — `crud=r/c/u`;
- `crudInventoryConfig`, `crudDocumentType`, `crudDocumentConfig` — также
  `crud=d&delFunc=delete` для удаления конфигурации, с проверкой роли куратора в целевом проекте;
- `invManage`: `setStatus`;
- `docManage`: загрузка, завершение/отмена загрузки, запуск/отмена обработки,
  состояние, предпросмотр, скрытие образов от набора, изменение области;
- `docImport`: предпросмотр, чтение сохранённых предпросмотров (`readPreviews`) и четыре штатных режима импорта;
- `presetManage`: `list/load/save/delete` для категорий 0 (поля) и 2 (импорт),
  `export/import/copy/applyFile` для JSON-пресетов полей. Тип объекта `dtype=0/1`.

Ответы JSONP штатных селекторов преобразуются в JSON. Шлюз назначает фиксированный
callback сам; произвольный JavaScript не принимается и не выполняется.
`presetManage/load` категории 0 заменяет конфигурацию полей; категории 2 только
возвращает JSON-настройки импорта. Настройки импорта не применяются к записям
до отдельного вызова `docImport`.
Вид документа выбирается в `crudDocumentList/c` полем `docDataType`:
0=таблица, 1=текст, 2=ссылка (с `docURL`). В `crud=u` сайт не меняет этот вид.

Разрешение операции шлюзом не даёт прав на объект: дальше действуют проверки
пользователя, проекта, родительских объектов и полей исходного обработчика.

`docImport/upload` в режиме `uploadMode=textToTable` принимает `textData` как
Base64 от байтов UTF-8 и `textFormat` (0–3) в теле формы. Параметр MCP `text`
принимает обычную строку и кодируется клиентом.

`docImport/readPreviews` принимает `pid`, `dtype`, `did` исходной цели. `did=-1`
означает предпросмотр создания документа. Без `ditid` возвращает `previews`
своих последних загрузок (`limit` от 1 до 20, по умолчанию 5), с `ditid` —
`preview` с матрицей `data`. `finishedDT` и `status` отражают записанную отметку
о завершении. Матрица удалённого штатной очисткой предпросмотра недоступна.
