# handlers/streamtele.py
"""Кнопка «🔄 Новая ссылка» под оповещением Streamtele."""
import asyncio
import logging

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery

from services import streamtele_pay

logger = logging.getLogger(__name__)

router = Router()

# Ссылки на фоновые задачи, чтобы их не собрал сборщик мусора
_tasks: set = set()


@router.callback_query(F.data == streamtele_pay.CALLBACK_NEW_LINK)
async def handle_new_link(callback: CallbackQuery, bot: Bot, session_factory) -> None:
    # Чужие чаты отсекает TargetChatFilter (outer middleware на callback_query)
    refusal = streamtele_pay.try_reserve_button()
    if refusal:
        await callback.answer(refusal, show_alert=True)
        return
    task = asyncio.create_task(streamtele_pay.send_new_link(bot, session_factory))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    await callback.answer("Готовлю ссылку, 1–2 минуты")
