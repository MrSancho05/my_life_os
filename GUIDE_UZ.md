# LIFE OS — Oddiy foydalanuvchi qo'llanmasi

Bu qo'llanma tizim kodiga asoslanib yozilgan. Unda tizim **hozir qanday ishlashi** yozilgan, orzu qilingani emas.
Qisqa qilib: kompyuter va telefon nima qilayotganingizni serverga yuboradi. Server tokenlarni hisoblaydi.
Telegram bot sizga xabar yozadi. Notion — vazifalar va hisobot daftari. Dashboard esa hammasini bitta ekranda ko'rsatadi.

---

## 1. Tizim qanday ulangan

```
 Windows PC                      Poco telefon
 (ActivityWatch +                (MacroDroid yoki boshqa
  pc_watcher.py)                  avtomatlashtirish ilovasi)
        │  har 10 soniyada oyna       │  HTTP POST
        │  tekshiriladi               │
        └──────────────┬──────────────┘
                       ▼
        Oracle server  (/home/opc/life_os_bot)
        ├─ webhook_server.py  → 8085-port: /api/activity, /api/dashboard, /webapp
        ├─ telemetry.db       → barcha daqiqalar, tokenlar, strek
        ├─ scheduler.py       → 06:00, 07:30, 22:15 avtomatik ishlar
        └─ bot.py             → Telegram bot (siz bilan gaplashadi)
                       │
          ┌────────────┼──────────────┐
          ▼            ▼              ▼
       Telegram      Notion        Dashboard
       (xabarlar,    (vazifalar,   (webapp/index.html —
        rutinalar)    kunlik log)   jangovar panel)
```

**Kompyuter (PC):**
- ActivityWatch (`localhost:5600`) qaysi oyna ochiqligini biladi.
- `pc_watcher.py` har 10 soniyada ActivityWatch'dan so'raydi va natijani serverga yuboradi.
- Kompyuterdan uzoqlashsangiz (AFK), o'sha vaqt umuman hisoblanmaydi.
- Internet uzilsa, voqealar `C:\life_os\state.json` faylida saqlanadi va keyin yuboriladi.
- Jurnal (log) fayli: `C:\life_os\watcher.log`.

**Telefon (Poco):**
- ⚠️ Repozitoriyada **tayyor telefon dasturi yoki MacroDroid fayli yo'q**. Telefon serverga o'zi xabar yuborishi kerak.
- Xabar `POST http://<SERVER_IP>:8085/api/activity` manziliga yuboriladi.
- Sarlavhada (header) `X-Webhook-Secret: <WEBHOOK_SECRET>` bo'lishi shart.

Misollar:

```json
{"device":"phone","app":"Quizlet","category":"focus","minutes":5}
```
```json
{"device":"phone","app":"Al Quran","category":"focus","minutes":5}
```
```json
{"device":"phone","category":"commute","mode":"bus","minutes":5}
```
```json
{"device":"phone","category":"commute","mode":"walking","minutes":5}
```

Qoidalar:
- `minutes` 1 dan 1440 gacha bo'lishi kerak.
- `event_id` ixtiyoriy (64 belgigacha). Bir xil `event_id` ikki marta hisoblanmaydi.

**MacroDroid'da taxminiy sozlash** (menyu nomlari versiyaga qarab farq qilishi mumkin):
1. Trigger: *Regular Interval* — har 5 daqiqada.
2. Constraint: *Application in foreground* — masalan, Quizlet.
3. Action: *HTTP Request*:
   - Method: POST.
   - URL: `http://<SERVER_IP>:8085/api/activity`.
   - Header: `X-Webhook-Secret` = sizning maxfiy kalitingiz.
   - Body (JSON): yuqoridagi misollardan biri.
4. Yo'l uchun alohida makro qiling: masalan, ekranga "Avtobusdaman" tugmasini qo'ying. U har 5 daqiqada `commute` / `bus` yuboradi.

**Telegram bot:**
- Buyruqlar:
  - `/start` yoki `/status` — bugungi vazifalar, har biri uchun **"✓ Bajarildi"** tugmasi va panel tugmasi.
  - `/app` — panelni ochish tugmasi.
  - `/schedule` — bugungi jadval.
  - `/plan` — chuqur reja. Uning ostidagi "✅ Notion'da yaratish" tugmasi vazifalarni Notion'ga yozadi.
  - `/bekor` — dalil kutishni bekor qilish (vazifa ochiq qoladi).
- Botga matn, ovoz yoki rasm yuborsangiz ham bo'ladi. Sun'iy intellekt (AI) tushunadi va Notion'dagi vazifani yangilaydi.

**Notion:**
- Vazifalar (Tasks), maqsadlar, tokenlar va kunlik log (Daily Log) shu yerda saqlanadi.
- Notion — **maqsad emas, faqat yordamchi vosita** (pastda batafsil).

**Pastki 6 ta doimiy tugma (2 qator × 3):**

| 1-qator | 📋 Bugun | ⚡ Holat | 🎯 Maqsadlar |
|---|---|---|---|
| **2-qator** | **😮‍💨 Reset** | **🧠 Agent** | **📊 Dashboard** |

| Tugma | Nima qiladi |
|---|---|
| 📋 Bugun | Bitta eng muhim vazifa (`[!]` birinchi), qolganlari "Navbatda yana N ta" deb yashiriladi. Ostida **✓ Bajarildi**, **🔪 Bo'lakla** va **🛡 Honor Pass**. Eng yaqin 2 ta muddat (deadline) ham shu yerda. |
| ⚡ Holat | Qulf holati va sababi, balans, fokus/yo'l/chalg'ish, strek, qurilmalar, **vites (1/2/3)**, **XP va daraja**, Honor Pass soni, 2 ta muddat. Ostida vites tugmalari va **🏆 XP Do'kon**. |
| 🎯 Maqsadlar | Ustuvor maqsad, bugun kerakli daqiqa va **📚 keyingi o'quv mavzusi**. Ostida **📚 So'z / Quiz**, **Quizlet eksport** va **🏆 XP Do'kon**. |
| 😮‍💨 Reset | Ishga kirisha olmayotganingizda 5 ta psixologik "qayta boshlash" usuli (pastda 5.2-bo'lim). |
| 🧠 Agent | 4 rol: 🧭 Strateg, 🛡 Nazoratchi, 📈 Xulosa, ✍️ Kotib. |
| 📊 Dashboard | Panelni ochadi. |
- Tugmalar yo'qolsa yoki eskirsa: `/kb` yuboring. Bot yangilanganda (yoki tunnel manzili o'zgarganda) tugmalar **jimgina**, bitta xabar bilan o'zi yangilanadi.
- **✍️ Kotib** — 10 daqiqa davomida yozgan/aytgan narsangiz vazifa yoki jadval o'zgarishiga aylanadi. Kotib vazifani o'zi "bajarildi" qila olmaydi va token bera olmaydi.
  - Kotib yana: **mukofot qo'shadi yoki o'zgartiradi** ("Do'konga 'Pizza kechasi' 1200 XP qo'sh"), **o'quv rejasiga mavzu qo'shadi** yoki **mavzuni bajarildi deb belgilaydi**.

**Dashboard (panel):**
- Panelni ochish uchun botdagi "📊 Dashboard" yoki "🚀 LIFE OS COMMAND CENTER" tugmasini bosing.
- ⚠️ Agar serverda `PUBLIC_URL` `http://` bilan boshlansa, panel **brauzerda** ochiladi.
- Telegram ichida, to'liq ekranda ochilishi uchun `https://` manzil kerak. Telegram `http` bilan Mini App ochishga ruxsat bermaydi.
- Pastki chap burchakdagi doimiy "Menu" tugmasi ham faqat `https` bo'lganda paydo bo'ladi.

---

## 2. "1 Maqsad = 1 Ilova" qoidasi

Har bir maqsadga faqat o'zining ruxsat berilgan ilovalari hisoblanadi. Qolgan hamma narsa — **chalg'ish**.

| # | Maqsad | Haftalik reja | Ruxsat berilgan ilova / sayt |
|---|---|---|---|
| 1 | **ML & Career** | 480 daq | VS Code (`code.exe`), PyCharm, Cursor, Jupyter, Colab, ActivityWatch sahifasi (`localhost:5600`) |
| 2 | **Ibodat va Intizom** | 210 daq | "Al Quran" / "Quran" ilovasi (telefonda) + Telegram'dagi rutina ro'yxatlari |
| 3 | **Arab Tili** | 540 daq | Quizlet (telefonda) |
| 4 | **Universitet (80/20)** | 180 daq | PDP, LMS, HEMIS saytlari |
| 5 | **Texnik Ingliz tili** | 180 daq | Ibrat (telefonda); PC'da: scikit-learn, docs.python, PyTorch, arXiv, HuggingFace hujjatlari |

Muhim nozikliklar:
- **PC'da faqat ML, Universitet va Ingliz tili** hisoblanadi.
  - Quizlet yoki Qur'on saytini kompyuterda ochsangiz, PC uni **chalg'ish** deb hisoblaydi.
  - Arab tili va Qur'on — telefonda.
  - PC'dagi Ingliz tili ro'yxatida "Ibrat" so'zi yo'q, shuning uchun Ibrat'ni telefonda ishlating.
- **VS Code har doim ML hisoblanadi**, qaysi fayl ochiq bo'lishidan qat'i nazar.
- Ilovaning o'zi ruxsat berilgan bo'lsa (masalan, `code.exe`), oyna sarlavhasi muhim emas.
- **Notion = yordamchi vosita, maqsad emas.**
  - **Cheklovsiz**: na token beradi, na oladi — vaqt limiti yo'q, hech qachon chalg'ishga aylanmaydi.
  - (Eski "kuniga 10 daqiqa" qoidasi bekor qilingan. `rules.json` da `notion` — neutral.)
- **Telegram (PC'da):**
  - Har kirganingizda **3 daqiqa bepul**.
  - 3 daqiqadan oshsa, ortiqcha vaqt chalg'ish hisoblanadi.
  - Telegramdan chiqib, qayta kirsangiz, 3 daqiqa yana noldan boshlanadi.
- **Ruxsat berilmagan ilova** (YouTube, o'yin, boshqa saytlar):
  - Agar tizim **QULFLANGAN** bo'lsa: PC ilovani darhol majburan yopadi (`taskkill`).
    ⚠️ Bu brauzer tabi bo'lsa, **butun brauzer yopiladi** (barcha tablar bilan).
  - Agar qulf **ochiq** bo'lsa: ilova yopilmaydi, lekin har daqiqasi uchun **−1 token** yechiladi.
  - Har 15 daqiqa chalg'ishdan keyin bot ogohlantirish yozadi.
- Windows tizim dasturlari hech qachon hisoblanmaydi va yopilmaydi. Masalan: Explorer, Task Manager, Sozlamalar, ActivityWatch va watcher'ning o'zi.

---

## 3. Tokenlar (tangalar) iqtisodiyoti

| Hodisa | Natija |
|---|---|
| Har **15 daqiqa** fokus (istalgan maqsad, kun davomida yig'iladi) | **+5 token** |
| Har **1 daqiqa** chalg'ish | **−1 token** |
| 22:15 da **bajarilmagan** bugungi vazifa | **0 token** (jarima o'chirilgan; `rules.json` da sozlanadi) |
| Ertalabki (06:00) yoki Qur'on rutinasini to'liq belgilash | Ibodatga **15 daqiqa** fokus yoziladi (bu ham tokenga qo'shiladi) |
| Vazifa **tasdiqlansa** (telemetriya, dalil yoki halol Ibodat tasdig'i) | **+5 token** |
| Bir vazifaning dalili bir kunda **2-marta va undan ko'p** rad etilsa | har rad uchun **−10 token** |
| Avtobus / piyoda yo'l | **0** — na qo'shiladi, na yechiladi |
| Notion (har qancha) | **0** |

**Kun soat 06:00 da boshlanadi**, yarim tunda emas.
- 06:00 da faqat **qarz** (minus balans) o'chiriladi.
- Ijobiy tokenlaringiz saqlanib qoladi.

**Qulf (Priority Gate) — 2 sabab bilan yopiladi:**
1. **`[!]` missiya kutilmoqda.**
   - Nomida `[!]`, "high" yoki "muhim" so'zi bor vazifa — ustuvor vazifa hisoblanadi.
   - Notion'dagi Priority maydoni "high/urgent/muhim" bo'lsa ham shunday.
   - Bunday vazifa bajarilmaguncha tizim **qulflangan**.
2. **Balans 0 yoki undan kam.**
   - Tokeningiz tugasa, tizim qulflanadi.

Qulflanganda PC ruxsat berilmagan ilovalarni darhol yopadi. Panel tepasida qizil **QULFLANGAN** yozuvi chiqadi.

**Qulfni qanday ochish mumkin:**
- `[!]` vazifani tugating va **"Bajarildi"** tugmasini bosing. Vazifa tekshiruvdan o'tgach (pastdagi 3.1-bo'lim) qulf ochiladi.
- Balans 0 dan kam bo'lsa, ruxsat berilgan ilovada ishlab token yig'ing (har 15 daqiqa = +5).

### 3.1. Anti-cheat: "✓ Bajarildi" endi tekshiriladi (3 qatlam)

"Bajarildi" tugmasini bosish (Telegram'da, panelda yoki botga "tugatdim" deb yozish) vazifani **darhol "Done" qilmaydi**.
Avval tizim tekshiradi. Sozlamalar `rules.json` faylidagi `anti_cheat` bo'limida.

**1-qatlam — Telemetriya.**
- Tizim vazifaning maqsadini aniqlaydi:
  - Notion'dagi Goal maydonidan;
  - bo'lmasa, nomidagi so'zlardan: "Kaggle/kod" → ML, "Quizlet/so'z" → Arab tili, "LMS/topshiriq" → Universitet va hokazo.
- Keyin bugun shu maqsad bo'yicha `telemetry.db`ga yozilgan fokus daqiqalarini sanaydi.
- Yozilgan daqiqalar rejadagining **kamida 70%** bo'lsa (masalan, 30 daqiqalik vazifa uchun 21 daqiqa) — vazifa avtomatik tasdiqlanadi va **+5 token** beriladi.
- Bitta daqiqa ikki vazifani tasdiqlay olmaydi: bir vazifa uchun ishlatilgan daqiqalar boshqasiga qayta sanalmaydi.

**2-qatlam — Dalil so'rovi.**
- Telemetriya yetmasa, vazifa ochiq qoladi.
- Bot Telegram'da dalil so'raydi va "12/21 daq" kabi hisobni ko'rsatadi.
- Panelda sariq **"NAZORATCHI · DALIL KERAK"** oynasi chiqadi.

| Maqsad | Qanday dalil kerak |
|---|---|
| ML & Career | Kod yoki natija skrinshoti, yoki GitHub commit havolasi |
| Arab Tili | Qisqa ovozli xabar (kamida 3 ta o'rganilgan so'z yoki gap) yoki Quizlet skrinshoti |
| Texnik Ingliz tili | Qisqa ovozli xabar yoki Ibrat/Docs skrinshoti + 1 gaplik xulosa |
| Universitet (80/20) | Konspekt yoki topshiriq rasmi, yoki 2 gaplik qisqa mazmun |
| Ibodat va Intizom | Dalil shart emas — halol tasdiq, lekin **faqat vaqt oynasida** (vazifa vaqtidan 15 daqiqa oldin — 3 soat keyin) |

**3-qatlam — Nazoratchi (AI tekshiruvchi).**
- Dalil so'ralgandan keyingi **rasm, ovozli yoki matnli xabaringiz** dalil sifatida tekshiriladi (3 soat ichida).
- Avval oddiy filtr ishlaydi:
  - "qildim", "bajarildi", "ok" kabi so'zlar va 20 belgidan qisqa matn — rad;
  - bo'sh rasm, bo'sh yoki 3 soniyadan qisqa ovoz — rad.
- Keyin AI dalilni vazifaga solishtiradi. Mos bo'lmasa yoki shubhali bo'lsa — rad.
- Tasdiqlansa: vazifa "Done" bo'ladi, **+5 token** va **+25 XP** beriladi.
- Rad etilsa: sababi yoziladi. Birinchi 2 ta rad — jarimasiz. Bir vazifa bir kunda **3-marta va undan ko'p** rad etilsa, har safar **−5 token**.

**Yengil dalil (qisqa vazifalar).**
- Rejadagi vaqti **45 daqiqadan kam** vazifada telemetriya yetmasa, rasm/ovoz shart emas.
- Bot (yoki panel) **1 qatorlik izoh** so'raydi: masalan, "Quizlet'da 15 ta so'z, 2 ta xato".
- Izoh aniq bo'lsa — darrov tasdiqlanadi. "qildim", "ok" kabi umumiy so'zlar — rad (3-raddan boshlab −5 token).
- Izohni panelning o'zida ham yozish mumkin ("Yuborish" tugmasi).

**🛡 Honor Pass (halol so'z).**
- Haftasiga **2 ta**. Dalil bera olmaydigan holatlar uchun (masalan, internet yo'q).
- Bosilsa, vazifa halol so'zingiz bilan yakunlanadi: +25 XP, +5 token.
- Hafta dushanba 06:00 da yangilanadi. Ishlatilmagan pass keyingi haftaga o'tmaydi.
- AI texnik sabab bilan javob bermasa, bu rad hisoblanmaydi — dalilni qayta yuboring.
- Dalil kutayotganda oddiy savol yozsangiz, u ham dalil deb tekshiriladi. Avval `/bekor` buyrug'ini yuboring.
- 22:15 dagi hisobotda bugun nechta dalil rad etilgani ko'rsatiladi.

**Bot orqali tugatish ("tugatdim" deb yozish) ham xuddi shu tekshiruvdan o'tadi.**
- Tekshiruvdan o'tmagan da'vo bo'lsa, AI bergan mukofot tokeni ham berilmaydi.

---

## 4. Yo'l vaqti (piyoda / avtobus)

- Telefon `category: commute` bilan `mode: walking` (piyoda) yoki `mode: bus` (avtobus) yuborsa, bu vaqt **alohida** yoziladi.
- Yo'l vaqti uchun **token yechilmaydi va qo'shilmaydi**. Bu chalg'ish emas.
- **Avtobus eslatmasi:**
  - Oxirgi 30 daqiqada kamida **10 daqiqa avtobus** yozilsa, bot shunday deydi:
    > 🚌 Avtobusdasiz — bugungi 15 ta yangi arabcha so'zni Quizlet'da takrorlang!
  - Bu eslatma ko'pi bilan **2 soatda bir marta** keladi.
- Avtobusda Quizlet ochsangiz, telefon uni **Arab Tili fokusi** sifatida yuboradi. Shunda vaqt foydali bo'ladi.
- 22:15 da kunlik yo'l vaqti Notion'dagi Daily Log'ga **"Commute Mins"** bo'lib yoziladi.
- Panelda "Yo'l vaqti" kartasi piyoda va avtobus daqiqalarini alohida ko'rsatadi.

---

## 5. Strek (ketma-ketlik) va himoya qalqonlari

Strek har kuni **22:15 da** tekshiriladi. Kun "hisobga o'tishi" uchun **3 ta qoida** bajarilishi shart:

1. **Barcha `[!]` vazifalar 100% bajarilgan.**
2. **Kunlik fokus normasi bajarilgan:**
   - Dushanba, Payshanba, Shanba — kamida **60 daqiqa**.
   - Seshanba, Chorshanba, Yakshanba — kamida **120 daqiqa**, shundan **ML kamida 90 daqiqa**.
   - Juma — kamida **45 daqiqa**.
3. **Chalg'ish 30 daqiqadan oshmagan.**

Panelning "Bugungi 3 qoida" kartasida qaysi qoida bajarilgani (✓) yoki bajarilmagani (✗) jonli ko'rinadi.

**Himoya qalqonlari (Freeze Shields):**
- Har **7 kun** uzluksiz strek uchun **+1 qalqon** olasiz. Ko'pi bilan **2 ta** saqlanadi.
- Qoidalar bajarilmagan kuni qalqon bo'lsa, u **avtomatik sarflanadi** va strek uzilmaydi.
- Qalqon bo'lmasa, strek **0 ga tushadi**.

**Unvon (rank)** strekga qarab beriladi:

| Strek | Unvon |
|---|---|
| 0–2 kun | YANGI ASKAR |
| 3–6 kun | JANGCHI |
| 7–13 kun | SARKARDA |
| 14–29 kun | STRATEG |
| 30+ kun | AFSONA |

90 kunlik issiqlik xaritasi ranglari:
- yashil — mukammal;
- to'q yashil — bajarilgan;
- ko'k — qalqon ishlatilgan yoki 1-vites bilan himoyalangan;
- qizil — uzilgan.

### 5.1. 3 vites (Gear) rejimi

Har kuni ertalab vites **3** ga qaytadi (06:00). Kayfiyat yoki vaqtga qarab Holat'da yoki panelda o'zgartiring:

| Vites | Nima talab qilinadi | Jarima |
|---|---|---|
| **3-vites** (odatiy) | Barcha vazifalar va to'liq fokus normasi | Odatiy |
| **2-vites** (og'ir kun) | Faqat **1 ta asosiy vazifa** + 10 daq yo'l quiz + 5 vaqt namoz. Fokus normasi 40% ga tushadi | Qolgan vazifalar ertaga — **jarimasiz** |
| **1-vites** (omon qolish) | Faqat 4 bandlik ro'yxat: **5 vaqt namoz**, **5 ta otjimaniya**, **3 ta arabcha so'z**, **ML faylni 5 daqiqa ochish** | **Nol jarima**, ro'yxat to'liq bajarilsa strek himoyalanadi (+15 XP) |

- 1-vites kuni strekni **oshirmaydi**, faqat uzilishdan saqlaydi. Qalqon ham sarflanmaydi.
- Ro'yxat bajarilmasa — oddiy qoida ishlaydi (qalqon yoki uzilish).
- Qoida: **ketma-ket 2 kun nol bo'lmasin.**

### 5.2. 😮‍💨 Reset — 5 ta qayta boshlash usuli

| Usul | Nima qilasiz |
|---|---|
| ⏱ 5 daq qoidasi | Faqat 5 daqiqa ishlang. Bot vazifani bo'laklaydi va 5 daqiqalik taymer qo'yadi. |
| 🌬 Nafas (90 son) | 4 soniya nafas olish, 6 soniya chiqarish — 90 soniya. |
| 🧭 Agar–Unda | Hozirgi vaqt oynasi uchun tayyor reja: "Agar telefonni olsam, unda…". |
| 🌊 10 daq kutish | Xohish to'lqinini kuzating: 10 daqiqa kuting, keyin qaror qiling. |
| 🪫 1-vitesga o'tish | Bugun juda og'ir bo'lsa — omon qolish ro'yxatiga o'tasiz. |

Chalg'ish ogohlantirishlari ostida ham **😮‍💨 Qayta boshlash** tugmasi bor.

### 5.3. 🔪 Bo'lakla (vazifani kichik qadamlarga bo'lish)

- Bugun ko'rinishida yoki panelda **🔪 Bo'lakla** ni bosing.
- Vazifa **3–5 ta kichik qadamga** bo'linadi (har biri 5–15 daqiqa, birinchisi ≤5 daqiqa). AI ishlamasa, tayyor shablon ishlatiladi.
- Bir vaqtda **faqat bitta qadam** ko'rinadi va "Qolgan bo'laklar: N" yoziladi.
- Har bir qadam uchun **✓ Tayyor (+5 XP)**. Panelda 5 daqiqalik taymer ham bor (▶ / ⏸ / ↺).
- Barcha qadamlar tugagach, odatdagidek **Bajarildi** ni bosasiz.

### 5.4. XP, daraja va 🏆 XP Do'kon

- XP — **doimiy** ball. Tokendan farqli, hech qachon yechilmaydi:
  - har bir fokus daqiqasi — **+1 XP**;
  - tasdiqlangan vazifa — **+25 XP**;
  - bo'lak (micro-step) — **+5 XP**;
  - quizdagi to'g'ri javob — **+3 XP**;
  - 1-vites ro'yxati — **+15 XP**.
- **Daraja** = 1 + (umrbod XP ÷ 500).
- **XP Do'kon** — real hayotdagi mukofotlar. Mukofot olganda faqat **"sarflash mumkin"** XP kamayadi; umrbod XP va daraja o'zgarmaydi.
- Boshlang'ich mukofotlar: Sevimli kofe/shirinlik (300), Erkin kino/o'yin kechasi (800), Yangi kitob yoki do'stlar bilan o'tirish (1500), 1-ML loyiha marra bayrami (3000). Kotib orqali o'zgartirsa bo'ladi.

### 5.5. Muddatlar (deadlines) va Yakshanba erkinligi

- `rules.json` dagi 4 ta muddat: 1-ML loyiha (2027-01-15), 200 ta faol arabcha so'z (2027-02-01), 90 kunlik ibodat mavsumi (2027-03-18), 3 ML loyiha + 800 so'z + 15 ariza (2027-06-01).
- Eng yaqin 2 tasi Holat, Bugun va panelda "N kun" bo'lib ko'rinadi.
- **Yakshanba erkinligi:** Dushanba–Shanba vazifalarining **kamida 85%** bajarilgan bo'lsa, yakshanba **14:00 dan** hamma narsa ochiq (qulf yo'q). Hisob 22:15 audit natijalaridan olinadi.

### 5.6. O'quv rejasi (`curriculum.json`)

- Har 5 maqsad uchun 80/20 tartibdagi mavzular ro'yxati.
- Ertalabki 07:30 brifing, Strateg va Bugun ko'rinishi **faqat navbatdagi bitta mavzuni** taklif qiladi.
- Yangi mavzu qo'shish yoki bajarildi deb belgilash: Kotibga yozing ("Arab tiliga 'Fe'l zamonlari' mavzusini qo'sh").
- Bot o'zgartirgan nusxa serverda `data/curriculum.json` da saqlanadi (git'ga tushmaydi).

### 5.7. So'zlar va Quiz (takrorlash tizimi)

- Botga **"so'zlarni qo'sh"** deb rasm, ovoz yoki matn yuboring (masalan, `كتاب - kitob`). Bot juftliklarni ajratib, kartochka qiladi; takrorlarini o'tkazib yuboradi.
- Dalil kutilayotgan bo'lsa, xabar avval dalil sifatida tekshiriladi. So'z qo'shish uchun "so'z" so'zini aniq yozing.
- `/quiz` — Telegram quiz so'rovnomalari. To'g'ri javob — **+3 XP**. Takrorlash oralig'i: 1 → 3 → 7 → 21 → 60 kun; xato bo'lsa — ertaga yana.
- `/export_quizlet` — barcha kartochkalarni Quizlet'ga import qilish uchun `.txt` (TSV) fayl qilib yuboradi.

---

## 6. Kun tartibi: 06:00 dan 22:15 gacha

**06:00 — Ertalabki rutina.**
- Bot "Ertalabki rutina" ro'yxatini yuboradi:
  - uyg'onish va tahorat;
  - Bomdod va 15 daqiqa Qur'on;
  - 20 ta otjimaniya va nonushta;
  - oila bilan vaqt;
  - sumka bilan chiqish.
- Har bir qadamni tugmasini bosib belgilang.
- **Hammasi belgilansa** — Ibodatga +15 daqiqa fokus yoziladi.
- Shu payt tungi qarz ham o'chiriladi.

**07:30 — Jangovar reja.**
- Bot kuchli AI bilan bugungi rejani yuboradi.
- Unda namoz vaqtlari (tahorat uchun 15 daqiqa buferi bilan) va bo'sh oynalar bor.
- Notion'da bugungi vazifalar 2 tadan kam bo'lsa, bot o'zi 2–3 ta vazifa yaratadi.
- Bugungi `[!]` vazifani shu yerda aniqlang.

**09:00 dan — Ish, yo'l, o'qish.**
- Ish soatlari jadvalda (`schedule.json`) belgilangan.
- Bo'sh vaqtda PC'da VS Code (ML) yoki PDP/LMS (Universitet) bilan ishlang. Har 15 daqiqa = +5 token.
- Avtobusda Quizlet oching (Arab Tili). Piyoda yurganda yo'l vaqti yoziladi.
- Har bir maqsad uchun faqat o'z ilovasini ishlating.

**Kechqurun:**
- Shomdan taxminan 25 daqiqa keyin bot **Qur'on eslatmasi**ni yuboradi (15 daqiqa).
- Uni belgilasangiz, Ibodatga yana +15 daqiqa yoziladi.
- Seshanba, Chorshanba va Yakshanba kechqurun — **"Oltin fokus oynasi"**. ML uchun eng yaxshi vaqt.

**Panelni (dashboard) qanday ishlatish:**
- Pastda atigi 2 ta bo'lim bor:
  - **Bugun** — OCHIQ / QULFLANGAN holati va sababi, token balansi, **vites tanlagich (1/2/3)**, eng yaqin **2 ta muddat**, 3 raqam (**Fokus**, **Yo'l**, **Chalg'ish**), hozirgi bitta vazifa: **Bajarildi**, **🔪 Bo'lakla** (bitta qadam + 5 daqiqalik taymer), **🛡 Honor Pass**; pastda "Qurilmalar holati".
  - **Tahlil** — **daraja va XP chizig'i**, **XP Do'kon** (mukofotni "Olish"), joriy strek, rekord, qalqon (X/2), 3 shart, 5 maqsad bo'yicha haftalik chiziqlar va keyingi mavzu, oxirgi 7 kunlik grafik.
- Vazifani tugatgach **"Bajarildi"** ni bosing.
  - Telemetriya yetarli bo'lsa — darrov tasdiqlanadi (+5 token).
  - Yetmasa — "Dalil kerak" bloki chiqadi: qisqa vazifa uchun izohni shu yerning o'zida yozasiz, uzun vazifa uchun rasm/ovozni Telegram'da botga yuborasiz.
- Yuqoridagi **⟳** — yangilash. Panel o'zi ham har 60 soniyada yangilanadi.
- Qurilma nuqtasi: yashil — 10 daqiqa ichida ko'rilgan, sariq — 1 soat ichida, kulrang — yo'q.

**22:15 — Kunlik audit (hisob-kitob).**
1. Bajarilmagan vazifa uchun jarima endi **0** (`rules.json` → `anti_cheat.unfinished_penalty`). 1- va 2-vites kunlari jarima umuman yo'q.
2. **Strek** tekshiriladi (3 qoida va qalqon).
3. Notion'dagi **Daily Log**ga yoziladi:
   - fokus daqiqalari;
   - chalg'ish daqiqalari;
   - yo'l daqiqalari;
   - rejalashtirilgan va bajarilgan vazifalar;
   - strek natijasi.
4. Bot sizga **hisobot** yuboradi.
5. **Kechki rutina:** ertangi sumka va kiyimni tayyorlash. Seshanba, Payshanba va Shanba kunlari dush ham eslatiladi.

---

## 7. Yangilash buyruqlari

### A) Oracle server (`/home/opc/life_os_bot`)

SSH orqali serverga kiring, keyin quyidagilarni ketma-ket bajaring.

```bash
cd /home/opc/life_os_bot
```
```bash
git pull origin main
```
Agar `venv` papkasi bo'lsa, uni yoqing:
```bash
source venv/bin/activate
```
```bash
pip install -r requirements.txt
```

Botni qayta ishga tushirish. Avval systemd xizmati bormi, tekshiring:
```bash
systemctl list-units --type=service | grep -i -E "bot|life"
```
Agar xizmat chiqsa (masalan, `lifeos.service`), uni qayta ishga tushiring (nomini o'zingiznikiga almashtiring):
```bash
sudo systemctl restart lifeos.service
```
Xizmat yo'q bo'lsa — eski jarayonni to'xtatib, yangisini fonda ishga tushiring:
```bash
pkill -f "python.*bot.py"
```
```bash
nohup python3 bot.py > bot.log 2>&1 &
```
Ishlayotganini tekshirish:
```bash
tail -n 30 bot.log
```

**Tunnel manzilini avtomatik yangilash (bir martalik o'rnatish):**
Skript faqat `cloudflared-lifeos` va `life_os_bot` xizmatlariga tegadi (boshqa botning `cloudflared` xizmatiga tegmaydi).
```bash
chmod +x scripts/sync_tunnel_url.sh
```
```bash
sudo cp deploy/lifeos_tunnel_sync.service deploy/lifeos_tunnel_sync.timer /etc/systemd/system/
```
```bash
sudo systemctl daemon-reload && sudo systemctl enable --now lifeos_tunnel_sync.timer
```
Tekshirish: `curl -s http://127.0.0.1:8085/healthz` → `{"ok": true}`; jurnal: `journalctl -u lifeos_tunnel_sync -n 30 --no-pager`.

**Bir martalik sozlamalar:**
- `.env` faylini **o'zingiz** tahrirlang: `nano .env`.
- Unda quyidagilar bo'lishi kerak:
  - `BOT_TOKEN`, `ADMIN_ID`, `GEMINI_API_KEY`;
  - `NOTION_TOKEN`, `DB_GOALS_ID`, `DB_TASKS_ID`, `DB_LOGS_ID`, `DB_TOKENS_ID`;
  - `WEBHOOK_SECRET`.
- `PUBLIC_URL=https://...` qo'ysangiz, panel Telegram ichida to'liq ekranda ochiladi. Cloudflare tunnel manzili o'zgarsa, quyidagi **tunnel-sync** buni o'zi yangilaydi (`data/webapp_url.txt` birinchi o'rinda o'qiladi).
- 8085-portni oching:
```bash
sudo firewall-cmd --permanent --add-port=8085/tcp && sudo firewall-cmd --reload
```
- Oracle Cloud konsolida (VCN → Security List) ham 8085/TCP ga kirishga ruxsat qo'shing.

### B) Windows kompyuter (`C:\life_os\pc_watcher.py`)

**PowerShell**ni oching va quyidagilarni ketma-ket bajaring.

1. Ishlayotgan eski watcher'ni to'xtating:
```powershell
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | ? { $_.CommandLine -like '*pc_watcher.py*' } | % { Stop-Process -Id $_.ProcessId -Force }
```
2. Yangi fayllarni yuklab oling:
```powershell
New-Item -ItemType Directory -Force C:\life_os\update | Out-Null
```
```powershell
Invoke-WebRequest https://raw.githubusercontent.com/mrsancho05/my_life_os/main/windows_client/pc_watcher.py -OutFile C:\life_os\update\pc_watcher.py
```
```powershell
Invoke-WebRequest https://raw.githubusercontent.com/mrsancho05/my_life_os/main/windows_client/install.ps1 -OutFile C:\life_os\update\install.ps1
```
3. O'rnating. `<SERVER_IP>` va `<WEBHOOK_SECRET>` o'rniga o'zingiznikini yozing:
```powershell
powershell -ExecutionPolicy Bypass -File C:\life_os\update\install.ps1 -ServerIp <SERVER_IP> -Secret <WEBHOOK_SECRET>
```

O'rnatuvchi nima qiladi:
- skriptni `C:\life_os` ga ko'chiradi;
- `requests` kutubxonasini o'rnatadi;
- `--test` bilan tekshiradi;
- Windows ishga tushganda watcher yashirin holda o'zi yonishi uchun Startup papkasiga `life_os_watcher.vbs` qo'yadi;
- watcher'ni darhol ishga tushiradi.

Eski `state.json` (yuborilmagan daqiqalar) saqlanib qoladi.

Muammo bo'lsa, tekshirish:
```powershell
python C:\life_os\pc_watcher.py --test
```
```powershell
Get-Content C:\life_os\watcher.log -Tail 30
```

**Esda tuting:** ActivityWatch ishlab turishi shart (`http://localhost:5600` brauzerda ochilishi kerak). Aks holda PC hech narsa yubora olmaydi.
