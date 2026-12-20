# Automatic quota protection برای 9Router

این پروژه یک افزونهٔ مستقل برای نصب رسمی Docker از `decolua/9router` است. بدون تغییر دادن Image خود 9Router، حدهای سراسری سهمیه و Override اختصاصی برای هر اتصال `Codex OAuth` را اضافه می‌کند.

## قابلیت‌ها

- حداقل سهمیهٔ باقی‌ماندهٔ ۵ ساعته و هفتگی به‌صورت سراسری
- حد اختصاصی ۵ ساعته و هفتگی برای هر اکانت
- فهرست پویا که با Providerهای فعلی 9Router همگام می‌شود
- حذف خودکار Override اکانت حذف‌شده
- Pause و Resume بر اساس هر دو پنجرهٔ سهمیه
- حفظ اکانتی که دستی غیرفعال شده است
- حفظ metadata موجود Provider هنگام ثبت marker افزونه
- تنظیمات پایدار و سرویس مستقل Systemd
- تست Upgrade با Digest، SQLite، Provider، API Key و Rollback
- تزریق پنل از مسیر Nginx و HTTPS موجود
- بخش اختصاصی باز و بسته‌شونده با چیدمان دسکتاپ و موبایل

## نصب با Codex

کل پوشه را به‌عنوان پروژهٔ Codex باز کنید. نشانی SSH و Origin داشبورد HTTPS را به Agent بدهید و از آن بخواهید نصب و راستی‌آزمایی را کامل کند.

```text
Automatic quota protection را با این کیت روی 9Router من نصب کن. با SSH داده‌شده Container درست را پیدا کن، تست ایزوله را اجرا کن، سرویس را نصب کن و تست زندهٔ HTTPS و Dashboard را کامل انجام بده.
```

این کیت Password، Token، API Key یا Private Key ندارد.

## فرمان‌های مستقیم

```bash
sudo ./scripts/install.sh --origin https://router.example.com
./scripts/test-isolated.sh
python3 scripts/test-panel.py
sudo ./scripts/check.sh
```

برای نصب از راه دور:

```bash
python3 scripts/remote.py deploy --host SERVER --user USER --origin https://router.example.com --ask-password
```

اگر چند نمونهٔ 9Router روی سرور وجود دارد، `--container` و در صورت نیاز `--site` را مشخص کنید. نصب‌کننده سرویس Compose انتخاب‌شده را ثبت می‌کند و پیش از تغییر فایل‌ها Backup می‌سازد.

## رفتار Upgrade

فقط از Release نسخه‌دار رسمی و Digest Manifest همان Platform استفاده کنید. هارنس ابتدا Image مقصد را در Containerهای ایزوله تست می‌کند، سپس فقط Router service انتخاب‌شده را تغییر می‌دهد. سلامت، نسخه، SQLite، Providerها، API Keyها، تنظیمات سهمیه و markerهای Pause بررسی می‌شوند. در خطا Compose و دادهٔ پایدار قبلی restore می‌شوند.

## پوشش تست

تست ایزوله Migration تنظیمات قدیمی سه‌فیلدی، حد سراسری، حد اختصاصی، حذف اکانت قدیمی، حفظ metadata، quota ناقص، بازیابی هفتگی و ۵ ساعته، خاموش‌کردن سوییچ، اکانت دستی غیرفعال و ماندگاری بعد از تعویض Container را پوشش می‌دهد.

تست پنل HTTPS injection، no-store، ورود داشبورد، نشست نامعتبر، کنترل Origin، اعتبارسنجی حدها، ذخیره، Reload، نمایش موبایل و تعامل Chromium را بررسی می‌کند.

## مجوز

MIT. جزئیات در [LICENSE](LICENSE) است.
