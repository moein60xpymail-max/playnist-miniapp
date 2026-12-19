# Playnist API v0.4.0

این API برای اتصال امن Playnist Mini App به باتی است که روی EthioDeploy باقی می‌ماند.

## متغیرهای محیطی Render
- `DATABASE_URL`: آدرس اتصال خارجی PostgreSQL در Neon (با TLS/SSL).
- `PLAYNIST_SYNC_SECRET`: رشته تصادفی محرمانه حداقل ۳۲ کاراکتر؛ با مقدار هم‌نام در بات یکسان باشد.
- `APP_JWT_SECRET`: رشته تصادفی مستقل حداقل ۳۲ کاراکتر.
- `APP_ALLOWED_USER_IDS`: شناسهٔ عددی تلگرام مالک بات؛ اجباری است و فقط همین حساب اجازهٔ ورود دارد.
- `BOT_TOKEN`: توکن بات تلگرام (همان BOT_TOKEN بات). فقط روی Backend تنظیم شود. برای پراکسی امن پخش صوت و کاور لازم است.

فایل `.env` یا رمز دیتابیس را در GitHub قرار ندهید.

## انتشار
این مخزن را به Render به‌عنوان Web Service وصل کنید. Root Directory خالی باشد چون فایل‌ها در ریشه‌اند. Build: `pip install -r requirements.txt` و Start: `uvicorn main:app --host 0.0.0.0 --port $PORT`.

## نسخهٔ ۰.۴.۰ — پخش و صفحه آلبوم
- پراکسی استریم کاور: `GET /api/v1/media/cover/{session_id}`
- پراکسی استریم ترک با پشتیبانی Range (seek): `GET /api/v1/media/track/{track_id}`
- احراز هویت رسانه با هدر Authorization یا پارامتر `access_token` (برای تگ audio/img)
- ستون‌های اختیاری `duration` و `mime_type` روی ترک‌ها (مهاجرت امن)
- endpoint جزئیات آلبوم غنی‌شده با has_cover و duration
- endpoint آرتیست‌های کاتالوگ: `GET /api/v1/artists` و `GET /api/v1/artists/{name}`
- file_id هرگز به Frontend ارسال نمی‌شود

### نسخه‌های قبلی
- v0.3.x: ورود کاتالوگ، حذف نشست/آلبوم خالی، CORS DELETE
- v0.2.x: کانال Import و snapshot
