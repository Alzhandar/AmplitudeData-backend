"""MCP server for AI assistants: read-only analytics tools behind a secret link."""
import asyncio
import json
import logging
from typing import Annotated, Any, Callable, Dict, Literal, Optional

import anyio.to_thread
from django.db import close_old_connections
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from analytics_mcp.access import SecretLinkMiddleware, caller
from analytics_mcp.reports import MAX_DAILY_DAYS, AnalyticsReports

logger = logging.getLogger(__name__)

# Heavy reports (visit cohorts) take seconds on the database: no more than this many at once.
MAX_PARALLEL_REPORTS = 3

INSTRUCTIONS = (
    'Аналитика мобильного приложения Avatariya (парки в Казахстане и Узбекистане): регистрации, билеты, купоны, '
    'скачивания и удаления в App Store и Google Play, возвраты гостей, события приложения. Только чтение и только '
    'итоговые цифры, без данных о конкретных людях. Даты в формате ГГГГ-ММ-ДД, часовой пояс Asia/Almaty, данные '
    'с 2025-09-22. kz — Казахстан (тенге), uz — Узбекистан (сумы). Если цифр нет, так и скажи, не додумывай.'
)

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

GroupBy = Annotated[
    Literal['day', 'week', 'month'],
    Field(
        description=(
            f'Разбивка периода: day — по дням (не больше {MAX_DAILY_DAYS} дней), week — по неделям с понедельника, '
            'month — по месяцам. По умолчанию week.'
        )
    ),
]
StartDate = Annotated[
    Optional[str],
    Field(description='Начало периода включительно, ГГГГ-ММ-ДД. Если не указано, то с 2025-09-22, первых данных.'),
]
EndDate = Annotated[
    Optional[str],
    Field(description='Конец периода включительно, ГГГГ-ММ-ДД. Если не указано, то сегодня.'),
]
StoreCountry = Annotated[
    Literal['all', 'kz', 'uz'],
    Field(description='Страна магазина: all — все страны (как в консолях App Store и Google Play), kz, uz.'),
]
CohortSegment = Annotated[
    Literal[
        'new', 'all_guests', 'bonus', 'bonus_all', 'coupon', 'coupon_all',
        'coupon_used', 'coupon_used_all', 'app', 'app_all',
    ],
    Field(description='Вид когорты, см. описание инструмента. По умолчанию new.'),
]

REGISTRATIONS = (
    'Регистрации в мобильном приложении по периодам, отдельно Казахстан (kz) и Узбекистан (uz). В каждой ячейке: '
    'registrations — все новые аккаунты; excluded — регистрации с устройств сотрудников (iPhone, на котором за неделю '
    'создано 5 и более аккаунтов); valid = registrations − excluded — настоящие регистрации; returned — из настоящих те, '
    'кто был в приложении после дня регистрации. totals — итоги за весь период. У периода in_progress=true — он ещё не '
    'закончился, partial=true — он обрезан выбранными датами.'
)
TICKETS = (
    'Покупки билетов через мобильное приложение по периодам, отдельно kz и uz: buyers — сколько гостей купили, '
    'tickets — сколько билетов, money — сумма в валюте страны (currencies: у kz тенге, у uz сумы). totals — итоги за '
    'весь период. У периода in_progress=true — он ещё не закончился.'
)
COUPONS = (
    'Купоны по периодам, отдельно kz и uz. groups — группы акций, sales — акции (id, group, name). rows: за каждый '
    'период, страну и группу issued — выдано купонов и used — применено купонов в этом периоде, в том числе выданных '
    'раньше. sale_stats — итоги по каждой акции за весь выбранный период: issued — выдано; used — применено; '
    'used_from_issued — сколько из выданных за период уже применено (вкладка «Купоны» на сайте показывает долю '
    'used_from_issued / issued как «Применено из выданных»); active — выдано, ещё не применено и срок не вышел; '
    'expired — срок вышел; used_undated — применены без даты, в строки периодов они не попали.'
)
STORE_STATS = (
    'Скачивания и удаления приложения в App Store (app_store) и Google Play (google_play) по периодам. Для каждого '
    'магазина: downloads — новые скачивания (App Store: «Первые загрузки»; Google Play: «New devices», установки на '
    'устройства впервые); redownloads — повторные загрузки (App Store: «Повторные загрузки»; Google Play: события '
    'установки минус новые устройства, то есть переустановки); total — общие скачивания, новые плюс повторные '
    '(App Store: «Все загрузки»; Google Play: все события установки, «Install events»; считают по-разному, Apple по '
    'Apple ID, Google по устройствам); deletions — удаления (App Store: только от пользователей, '
    'разрешивших делиться данными; Google Play: удаления пользователями). null — данных за период ещё нет: Google '
    'присылает их с задержкой в несколько дней, coverage показывает, по какую дату данные есть. Дни App Store считаются '
    'по тихоокеанскому времени. Цифры совпадают с консолями магазинов.'
)
VISIT_COHORTS = (
    'Возвраты гостей в парк: когорты по месяцу первого действия, начиная с января 2026. Вид задаёт segment: '
    'new — новые гости и их второй визит; all_guests — все гости, новые и нет; bonus — тратят бонусы (первое списание '
    'бонусов, потом следующее); coupon — выдали купон, пришёл в парк в следующие дни; coupon_used — выдали купон, '
    'потом применил купон (день выдачи считается); app — пришёл через приложение (отметка приложения и начисленные '
    'в тот день бонусы). С суффиксом _all (bonus_all, coupon_all, coupon_used_all, app_all) — то же для всех гостей, '
    'без суффикса только для новых. В ответе три блока: kz, uz и all (оба вместе). В каждом по месяцам: users — размер '
    'когорты, returned — вернулись, cumulative — сколько вернулось к N-му дню (ключи — дни из cumulative_days), '
    'intervals — когда вернулись (интервалы из buckets, not_returned — не вернулись), spend — сколько денег (money) и '
    'бонусов (bonus) потратили. in_progress=true — месяц ещё идёт, цифры неполные. Деньги: kz в тенге, uz в сумах, '
    'all в тенге (currency). Первый расчёт идёт до 15 секунд, дальше час лежит в кэше.'
)
APP_EVENTS = (
    'Сколько раз каждое событие в мобильном приложении произошло за период, по данным Amplitude, только счётчики. '
    'items: name — название события, label — название по-русски, count — сколько раз. query — часть названия '
    '(по-английски или по-русски). Считаются limit самых частых за текущую неделю событий (по умолчанию 20, '
    'максимум 50); limited=true — подходящих событий больше, чем посчитано, сузьте query.'
)


def _as_result(payload: Dict[str, Any]) -> CallToolResult:
    """The report as one compact JSON text: the assistant reads the text, and indentation only costs it tokens."""
    text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return CallToolResult(content=[TextContent(type='text', text=text)])


async def _in_thread(build: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    def run() -> Dict[str, Any]:
        close_old_connections()
        try:
            return build()
        finally:
            close_old_connections()

    return await anyio.to_thread.run_sync(run)


def build_server(reports: Optional[AnalyticsReports] = None) -> FastMCP:
    """The MCP server with its six read-only tools. Without a link in front of it nobody should reach it."""
    source = reports or AnalyticsReports()
    slots = asyncio.Semaphore(MAX_PARALLEL_REPORTS)
    # Stateless and plain JSON: each call is one request and one answer, which any proxy in front handles.
    mcp = FastMCP(
        'avatariya-analytics',
        instructions=INSTRUCTIONS,
        stateless_http=True,
        json_response=True,
        # The server answers on a public host behind the secret link; the host check is made for localhost servers.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    async def serve(tool: str, build: Callable[[], Dict[str, Any]]) -> CallToolResult:
        async with slots:
            logger.info('Analytics MCP tool called: tool=%s caller=%s', tool, caller.get() or '-')
            return _as_result(await _in_thread(build))

    @mcp.tool(name='get_registrations', description=REGISTRATIONS, annotations=READ_ONLY)
    async def get_registrations(
        group_by: GroupBy = 'week', start_date: StartDate = None, end_date: EndDate = None
    ) -> CallToolResult:
        return await serve(
            'get_registrations',
            lambda: source.registrations(group_by=group_by, start_date=start_date, end_date=end_date),
        )

    @mcp.tool(name='get_tickets', description=TICKETS, annotations=READ_ONLY)
    async def get_tickets(
        group_by: GroupBy = 'week', start_date: StartDate = None, end_date: EndDate = None
    ) -> CallToolResult:
        return await serve(
            'get_tickets', lambda: source.tickets(group_by=group_by, start_date=start_date, end_date=end_date)
        )

    @mcp.tool(name='get_coupons', description=COUPONS, annotations=READ_ONLY)
    async def get_coupons(
        group_by: GroupBy = 'week', start_date: StartDate = None, end_date: EndDate = None
    ) -> CallToolResult:
        return await serve(
            'get_coupons', lambda: source.coupons(group_by=group_by, start_date=start_date, end_date=end_date)
        )

    @mcp.tool(name='get_store_stats', description=STORE_STATS, annotations=READ_ONLY)
    async def get_store_stats(
        group_by: GroupBy = 'week',
        start_date: StartDate = None,
        end_date: EndDate = None,
        country: StoreCountry = 'all',
    ) -> CallToolResult:
        return await serve(
            'get_store_stats',
            lambda: source.store_stats(
                group_by=group_by, start_date=start_date, end_date=end_date, country=country
            ),
        )

    @mcp.tool(name='get_visit_cohorts', description=VISIT_COHORTS, annotations=READ_ONLY)
    async def get_visit_cohorts(segment: CohortSegment = 'new') -> CallToolResult:
        return await serve('get_visit_cohorts', lambda: source.visit_cohorts(segment=segment))

    @mcp.tool(name='get_app_events', description=APP_EVENTS, annotations=READ_ONLY)
    async def get_app_events(
        start_date: StartDate = None,
        end_date: EndDate = None,
        query: Annotated[Optional[str], Field(description='Часть названия события, до 100 знаков.')] = None,
        limit: Annotated[int, Field(description='Сколько событий посчитать, от 1 до 50.')] = 20,
    ) -> CallToolResult:
        return await serve(
            'get_app_events',
            lambda: source.events_count(start_date=start_date, end_date=end_date, query=query, limit=limit),
        )

    return mcp


def build_app(keys: Dict[str, str], reports: Optional[AnalyticsReports] = None):
    """The ASGI app: the MCP endpoint at /<key>/mcp, a plain 200 at /health, 404 for everything else."""
    return SecretLinkMiddleware(build_server(reports).streamable_http_app(), keys)
