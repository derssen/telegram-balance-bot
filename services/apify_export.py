# services/apify_export.py
import logging
from apify_client import ApifyClient
from config import SETTINGS

logger = logging.getLogger(__name__)

async def run_visual_report():
    """
    Запускает Apify Actor, ждет завершения и возвращает буферы картинок.
    """
    if not SETTINGS.APIFY_TOKEN or not SETTINGS.APIFY_ACTOR_ID:
        logger.error("Apify Token or Actor ID is missing!")
        return None, None

    client = ApifyClient(SETTINGS.APIFY_TOKEN)

    try:
        logger.info("🚀 Запускаем Apify Actor для скриншотов...")
        
        # Запуск актора и ожидание завершения
        # Если вы используете сохраненный Task, используйте client.task(id).call()
        run = client.task(SETTINGS.APIFY_ACTOR_ID).call()
        
        dataset_id = run.get("defaultKeyValueStoreId")
        logger.info(f"Apify Run Finished. KVS ID: {dataset_id}")

        # Скачиваем Callii
        logger.info("Скачиваю SCREENSHOT_CALLII...")
        callii_record = client.key_value_store(dataset_id).get_record("SCREENSHOT_CALLII")
        callii_bytes = callii_record["value"] if callii_record else None

        # Скачиваем Wazzup
        logger.info("Скачиваю SCREENSHOT_WAZZUP...")
        wazzup_record = client.key_value_store(dataset_id).get_record("SCREENSHOT_WAZZUP")
        wazzup_bytes = wazzup_record["value"] if wazzup_record else None

        return callii_bytes, wazzup_bytes

    except Exception as e:
        logger.error(f"Ошибка при работе с Apify: {e}")
        return None, None