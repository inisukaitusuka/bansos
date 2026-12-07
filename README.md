# Telegram AI Bot v3 (Auto-Continue, Auto-ZIP & Mid-Stream Recovery)

Bot Telegram Python berbasis OpenAI-compatible API dengan fitur Auto-Continue (menyambung otomatis output yang terpotong), Auto-ZIP untuk output file/kode (termasuk blok yang terpotong), perbaikan Markdown Telegram, dan pembaca lampiran universal.

## Pembaruan v3

- **Auto-Continue Otomatis (`AUTO_CONTINUE_MAX=3`)**: Jika server API memotong jawaban di tengah script (karena batas token atau *stream interrupted*), bot otomatis mengirim permintaan lanjutan, menggabungkannya tanpa duplikasi baris/tag fence, lalu mengemas hasil utuhnya ke `.zip`.
- **Auto-ZIP untuk Blok Kode Terpotong**: `packager.py` sekarang tetap menangkap dan membungkus file kode meski blok ```` ``` ```` belum sempat ditutup oleh model, sehingga kode panjang tidak lagi tumpah mentah ke chat Telegram.
- **Pemulihan Mid-Stream Error**: `ai_client.py` sekarang menangani `openai.APIError: The stream was interrupted` di tengah proses streaming tanpa membuang kode yang sudah berhasil diterima.
- **Perintah `/lanjut` (atau `/continue`)**: Menyambung manual output terakhir yang masih terpotong lalu mengirim ulang arsip `.zip` versi lengkap.

## Instalasi / Update

```bash
unzip -o telegram-ai-bot-v3.zip
cp -r telegram-ai-bot/*.py /root/ai/
cd /root/ai
source venv/bin/activate
python bot.py
```
