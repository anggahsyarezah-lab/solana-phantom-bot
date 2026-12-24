# ApexPump — Solana Phantom Mobile PWA

Aplikasi web mobile (PWA) bertema hitam pekat (#000000) dengan aksen hijau neon (#00ff88) dan merah (#ff3b5c) untuk **memindai token baru pump.fun**, menjalankan **paper trading (SIM)**, dan — bila Anda mau — melakukan **swap nyata lewat Phantom Wallet secara non-custodial**.

> **Keamanan utama:** aplikasi ini **tidak pernah meminta, menyimpan, atau mengirim private key / seed phrase**.
> Setiap transaksi nyata dibuat dalam bentuk **unsigned transaction**, lalu **ditandatangani hanya di dalam Phantom** setelah Anda menekan **Approve** di pop-up resmi Phantom.

---

## 1. Isi paket

| File | Fungsi |
|---|---|
| server.py | Server FastAPI + WebSocket /ws : stream PumpPortal, polling harga via RPC Solana, fallback SIM feed, endpoint Phantom (saldo + build unsigned swap) |
| filters.py | Mesin **7/7 Security & Traction Filter** + Analyst Score 0–100 |
| paper_trader.py | Mesin paper trading SIM (saldo awal $50, batas rugi harian 20%, proteksi anomali harga) |
| static/index.html | Tampilan mobile (PWA) + integrasi Phantom di browser |
| static/manifest.json, static/sw.js | Konfigurasi PWA + service worker (bisa "Add to Home Screen") |
| static/icon-192.png, static/icon-512.png | Ikon aplikasi |
| run.sh / run.bat | Menjalankan di Linux/macOS / Windows |
| Procfile, render.yaml | Deploy ke hosting HTTPS gratis (mis. Render) |
| requirements.txt, .env.example | Dependensi & contoh konfigurasi |

---

## 2. Menjalankan di PC / laptop

**Windows:** klik dua kali run.bat
**Linux / macOS:**
~~~bash
chmod +x run.sh
./run.sh
~~~

Saat start, server mencetak alamat seperti:
~~~
Di komputer ini      : http://127.0.0.1:8083
Dari HP (Wi-Fi sama) : http://192.168.x.x:8083
~~~

Buka http://127.0.0.1:8083 di browser komputer. Butuh Python 3.9+ dan koneksi internet (tanpa internet, aplikasi otomatis memakai **SIM Feed** berisi token simulasi).

---

## 3. Membuka di HP Android lewat browser Phantom

Phantom **hanya mengizinkan koneksi wallet pada halaman HTTPS** (kecuali localhost). Jadi ada 3 pilihan:

### A. Paling mudah & bisa dari mana saja: deploy ke Render (HTTPS gratis)
1. Upload folder ini ke repository GitHub Anda.
2. Di https://render.com → **New → Web Service** → pilih repo tersebut. Render membaca render.yaml (build: pip install -r requirements.txt, start: python server.py).
3. Setelah aktif Anda mendapat URL seperti https://apexpump-xxxx.onrender.com.
4. Buka aplikasi **Phantom** di HP → tab **Browser** (ikon glob/kompas) → ketik URL https://... tersebut.
5. Tekan **Connect Phantom** → setujui koneksi. Tombol kanan atas akan menampilkan alamat singkat (mis. 7xK9...3mPq) dan saldo SOL asli.

### B. Satu Wi-Fi dengan PC (tanpa hosting) — hanya untuk melihat dashboard
Buka http://192.168.x.x:8083 (IP yang dicetak server) di Chrome HP. Mode SIM berjalan normal, tetapi **Phantom tidak akan muncul** karena alamatnya HTTP biasa. Untuk Phantom tetap gunakan cara A atau C.

### C. HTTPS lokal dengan tunnel (opsional)
Jalankan server di PC, lalu buat tunnel HTTPS, misalnya:
~~~bash
cloudflared tunnel --url http://localhost:8083
~~~
Buka URL https://xxxx.trycloudflare.com yang muncul di **browser dalam aplikasi Phantom**.

### Jika dibuka di Chrome biasa (bukan browser Phantom)
Tombol kanan atas berubah menjadi **Open in Phantom App**. Satu ketukan akan membuka halaman ini di browser dalam aplikasi Phantom (deep link https://phantom.app/ul/browse/...).

### Menjadikan aplikasi seperti app di HP (Add to Home Screen)
Di browser (Chrome Android): menu **⋮ → Add to Home screen / Install app**. Ikon ApexPump akan muncul di layar utama dan terbuka full-screen. Catatan: shortcut dari layar utama biasanya terbuka di Chrome; untuk **Connect Phantom**, buka URL lewat browser di dalam aplikasi Phantom.

---

## 4. Tampilan & kontrol

- **Bar atas:** nama ApexPump, status feed (pump.fun Connected = data asli / SIM Feed = simulasi), tombol **Connect Phantom**.
- **SESSION BALANCE:** angka besar saldo. Toggle **SIM** (saldo virtual $50) atau **PHANTOM** (saldo SOL asli + nilai USD). Di bawahnya: PnL & multiplier, status (scanning / holding $TOKEN), jam, timer sesi, tombol **Start / Pause / Summary / ⚙**.
- **Grafik token aktif:** ticker, umur token, *Analyst score* dan *passed X/7 checks*, Market Cap live, grafik canvas, bar **Bonding Progress**, daftar 7 cek.
- **Action bar:** status SIM (BUY / SOLD +$ / STOP -$), pilihan jumlah **0.02 / 0.05 / 0.1 SOL**, tombol **BUY WITH PHANTOM** dan **SELL 100%**.
- **LIVE FEED:** kartu merah **REJECT** (alasan + tag SKIP/BLOCKED), kartu kuning **WATCH** (menunggu traction), kartu hijau **BUY/PASSED**. Ketuk kartu mana pun untuk menampilkannya di grafik.
- **Footer:** ANALYZED | REJECTED | RUGS BLOCKED | TRADES.
- **Summary:** ringkasan sesi (saldo awal/akhir, multiplier, statistik, daftar trade). **Stop Session** menghentikan sesi SIM dan menutup posisi SIM.

---

## 5. Penjelasan 7/7 checks

| # | Cek | Lolos bila |
|---|---|---|
| 1 | Dev Buy Limit | pembelian awal dev ≤ 8% suplai |
| 2 | Liquidity / SOL Reserve | cadangan SOL di bonding curve ≥ batas, bukan cadangan abnormal |
| 3 | Bonding Curve Window | progres bonding di antara min (default 6%) dan max (70%). Dengan **Wait for Traction** aktif, token yang masih di bawah min **tidak langsung dibeli**: masuk daftar WATCH dan dicek ulang setiap update harga sampai ada traction (atau kedaluwarsa setelah 10 menit → SKIP "low bonding") |
| 4 | Not Mayhem Mode | bukan launch "mayhem mode" pump.fun (saat ini sangat banyak launch seperti ini) |
| 5 | Creator / Serial Dev Check | creator tidak meluncurkan ≥ 3 token dalam 1 jam |
| 6 | Clean Metadata / Anti-Spam | nama/simbol valid, tanpa kata spam/link, bukan simbol duplikat |
| 7 | GoPlus / Token Risk Check | GoPlus tidak menandai mint/freeze authority aktif, transfer hook, non-transferable, dll. Jika token terlalu baru untuk terindeks, dicek ulang beberapa kali lalu dianggap lolos dengan catatan (fallback) |

**Analyst Score 0–100** adalah skor heuristik tambahan. Semua pengaturan bisa diubah lewat tombol ⚙.

---

## 6. Mode SIM vs mode Phantom

**SIM (default)** — otomatis penuh seperti di video, tetapi uangnya virtual. Bot membeli token yang lolos 7/7 (dengan fee + slippage tiruan), lalu keluar dengan take profit, stop loss, trailing, atau time stop. Cocok untuk menguji filter tanpa risiko.

**PHANTOM (semi-otomatis, non-custodial)** — bot **tidak** trading otomatis dengan uang asli. Alurnya:
1. Hubungkan Phantom (saldo SOL asli tampil).
2. Pilih token dari LIVE FEED, lihat skor & 7/7 checks.
3. Pilih jumlah SOL → tekan **BUY WITH PHANTOM** → server meminta transaksi unsigned dari **PumpPortal Local Trade API** (fallback **Jupiter** untuk token yang sudah graduated) → pop-up **Approve** resmi Phantom muncul → Anda setujui → muncul link **Solscan** transaksi.
4. **SELL 100%** menjual seluruh token tersebut dari wallet Anda dengan cara yang sama.

Jika token yang dipilih tidak lolos 7/7, aplikasi meminta konfirmasi tambahan sebelum membeli.

---

## 7. Peringatan jujur soal risiko meme-coin

- Sebagian besar token pump.fun baru langsung turun setelah rilis; banyak yang merupakan scam / rug pull.
- Filter 7/7 **mengurangi** risiko yang jelas terlihat, tetapi **tidak menjamin** token aman atau menghasilkan profit.
- Hasil mode SIM bukan jaminan hasil nyata. Slippage, priority fee, dan keterlambatan jaringan bisa membuat hasil nyata lebih buruk.
- Video promosi bot trading di media sosial sering merupakan simulasi/animasi, bukan bukti profit akun live.
- Gunakan hanya dana yang siap hilang. Selalu periksa detail transaksi di pop-up Phantom sebelum menekan Approve.
- Jangan pernah memberikan seed phrase / private key kepada siapa pun atau aplikasi apa pun.
