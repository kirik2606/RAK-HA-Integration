"""Bound, versioned descriptive catalog. Never executes code or authorizes a request."""
from .scenarios import (NUMERIC_FIELDS, BINARY_FIELDS, SCENARIO_ACTIONS,
                        MAX_SCENARIOS, MAX_CONDITIONS, NOTIFICATION_LIMITS, InvalidScenario)
from .telemetry import FIELDS

SCHEMA_VERSION = 1
FIELD_LABELS = {
    "speed": "Скорость", "rpm": "Обороты двигателя",
    "battery_voltage": "Напряжение аккумулятора", "fuel_level": "Уровень топлива",
    "temperature": "Температура салона", "outside_temperature": "Наружная температура",
    "engine_temperature": "Температура двигателя", "odometer": "Пробег",
    "ignition": "Зажигание", "connection": "Связь", "guard": "Охрана",
    "alarm": "Тревога", "driver_door": "Дверь водителя",
    "front_pass_door": "Передняя пассажирская дверь",
    "rear_left_door": "Задняя левая дверь", "rear_right_door": "Задняя правая дверь",
    "trunk": "Багажник", "hood": "Капот",
}
ACTION_LABELS = {
    "start": "Автозапуск", "stop": "Отмена автозапуска",
    "guard_on": "Поставить на охрану", "guard_off": "Снять с охраны",
    "notify": "Уведомление в Home Assistant",
}


def option(value, label):
    return {"value": value, "label": label}


def param(key, label, kind, **metadata):
    return {"key": key, "label": label, "type": kind, "required": True, **metadata}


def scenario_catalog(resolver, action_available):
    fields = []
    for key in sorted(NUMERIC_FIELDS | BINARY_FIELDS):
        try:
            available = isinstance(resolver(key), str)
        except (InvalidScenario, ValueError, TypeError):
            available = False
        numeric = key in NUMERIC_FIELDS
        fields.append({"id": key, "label": FIELD_LABELS[key],
                       "type": "number" if numeric else "boolean",
                       "unit": FIELDS[key].unit, "available": available,
                       "operators": ([option("gt", "Больше"), option("lt", "Меньше")] if numeric
                                     else [option("eq", "Равно"), option("ne", "Не равно")])})
    days = param("weekdays", "Дни недели", "multi_enum",
                 options=[option(i, day) for i, day in enumerate(("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"))],
                 min_items=1, max_items=7, default=list(range(7)))
    hold = param("hold_seconds", "Удержание, секунд", "integer", minimum=0, maximum=86400, default=0)
    triggers = [
        {"id": "time", "label": "По времени", "params": [
            param("at", "Время", "time"), days]},
        {"id": "interval", "label": "По интервалу", "params": [
            param("minutes", "Интервал, минут", "integer", minimum=5, maximum=1440),
            param("start", "Начало окна", "time"), param("end", "Конец окна", "time"), days],
         "constraints": [{"type": "different", "keys": ["start", "end"]}]},
        {"id": "transition", "label": "Изменение состояния", "params": [
            param("field", "Датчик", "field", field_type="boolean"),
            param("from", "Исходное состояние", "boolean", default=False),
            param("to", "Новое состояние", "boolean", default=True), hold],
         "constraints": [{"type": "different", "keys": ["from", "to"]}]},
        {"id": "threshold", "label": "Числовой порог", "params": [
            param("field", "Датчик", "field", field_type="number"),
            param("direction", "Сравнение", "enum", options=[option("above", "Выше"), option("below", "Ниже")]),
            param("value", "Значение", "number", minimum=-1e12, maximum=1e12, unit_from="field"), hold]},
    ]
    warnings = {
        "start": "Не запускайте двигатель в закрытом помещении. Действуют защитные условия HA.",
        "stop": "Отмена автозапуска: действуют обязательные защитные условия HA.",
        "guard_on": "Автоматическая постановка на охрану без подтверждения при каждом срабатывании.",
        "guard_off": "Автоматическое снятие с охраны может открыть автомобиль без вашего присутствия.",
        "notify": "Уведомление внутри Home Assistant, не push на телефон.",
    }
    actions = []
    for action, label in ACTION_LABELS.items():
        params = []
        if action == "notify":
            params = [param(k, "Заголовок" if k == "title" else "Сообщение", "string",
                            min_length=1, max_length=n, multiline=k == "message", literal=True)
                      for k, n in NOTIFICATION_LIMITS.items()]
        actions.append({"id": action, "label": label, "available": bool(action_available(action)),
                        "params": params, "warning": warnings[action]})
    assert set(ACTION_LABELS) == SCENARIO_ACTIONS
    return {"schema_version": SCHEMA_VERSION, "locale": "ru",
            "limits": {"max_scenarios": MAX_SCENARIOS, "max_triggers": 1,
                       "max_conditions": MAX_CONDITIONS, "max_group_depth": 2, "max_actions": 1},
            "name": param("name", "Название", "string", min_length=1, max_length=100),
            "fields": fields, "triggers": triggers, "actions": actions,
            "conditions": {"optional": True, "groups": [option("and", "И"), option("or", "ИЛИ")],
                           "leaf": [param("field", "Датчик", "field"),
                                    param("operator", "Сравнение", "field_operator", field_from="field"),
                                    param("value", "Значение", "field_value", field_from="field",
                                          minimum=-1e12, maximum=1e12)]}}
