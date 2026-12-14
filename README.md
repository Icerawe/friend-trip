# ทริปป่วน (friend-trip)

เว็บโหวตเลือกทริปในกลุ่มเพื่อน ทุกคนสุ่มได้ตัวละคร (บทบาท) ที่มีน้ำหนักเสียงไม่เท่ากัน
คะแนนของแต่ละบทบาทสุ่มใหม่ทุกวัน ใครได้บทบาทอะไรและโหวตอะไร ถูกซ่อนไว้จนทุกคนโหวตครบ
ออกแบบให้เล่นบนมือถือเป็นหลัก

- พฤติกรรมทั้งหมด: [docs/spec/workflow.md](docs/spec/workflow.md)
- แท็บคิดเงิน (บันทึกค่าใช้จ่าย หาร สรุปใครโอนให้ใคร): [docs/spec/bill.md](docs/spec/bill.md)
- เลือกบทที่ไม่อยากได้ก่อนสุ่ม: [docs/spec/avoid-roles.md](docs/spec/avoid-roles.md)
- สรุปทริป (บริจาคให้ผู้พัฒนาผ่าน QR พร้อมเพย์): [docs/spec/donate.md](docs/spec/donate.md)
- เครื่องมือเที่ยว (ค่าใช้จ่ายส่วนตัว วลี เช็กลิสต์ ยังไม่มีหน้าเว็บ): [docs/spec/trip-tools.md](docs/spec/trip-tools.md)
- ดีไซน์ต้นแบบและที่มาของกติกา: [CHANGELOG.md](CHANGELOG.md) และ [docs/ui/v0-draft.html](docs/ui/v0-draft.html) (draft เดิม ไม่ได้ใช้รันจริง)

## Stack

- **Backend:** FastAPI + psycopg 3 (connection pool) ใน [app/main.py](app/main.py)
- **DB:** PostgreSQL (ใช้ Supabase) สร้างตารางเองตอนแอปเริ่ม จาก [app/schema.sql](app/schema.sql)
- **หน้าเว็บ:** HTML/JS ไฟล์เดียวใน [app/static/index.html](app/static/index.html) ไม่ต้อง build ดึงสถานะจาก `/api/state` ทุก 3 วินาที
- **Package:** [uv](https://docs.astral.sh/uv/) และ Python 3.12
- **Deploy:** Render ผ่าน [render.yaml](render.yaml)

## รันในเครื่อง

```bash
cp .env.example .env      # แล้วใส่ค่าจริง
uv sync
uv run python -m app   # http://127.0.0.1:8000, auto-reload, อ่าน .env เอง
```

- `.env` ในเครื่องใช้ค่าของ uat ทั้งหมด บวก `DEV_LOGIN=1` (เข้าด้วยชื่อแทน LINE) ดู [multi-trip.md](docs/spec/multi-trip.md)
- หน้าแรก: http://localhost:8000 (ทริปของฉัน / สร้างทริป) · ทริป: http://localhost:8000/t/{รหัส}
- ทดสอบหลายผู้เล่นพร้อมกัน: เปิด incognito หรือเบราว์เซอร์อื่น เพราะ 1 cookie = บัญชี 1 คน

## Environment variables

| ตัวแปร | ค่า |
|---|---|
| `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` | ค่าเชื่อมต่อ Postgres (Supabase pooler แบบ session mode ใช้ port 5432) |
| `DB_SSLMODE` | ค่าเริ่มต้น `require` |
| `DB_SCHEMA` | schema ที่เก็บตาราง: prod `friendtrip_prod` / uat `friendtrip_uat` (ต้องตั้งเสมอ) |
| `DB_POOL_MAX` | จำนวน connection สูงสุด ค่าเริ่มต้น 5 |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_ENDPOINT_URL`, `S3_REGION` | ที่เก็บรูปใบเสร็จ (Supabase Storage แบบ S3) ใช้ key ชุดเดียวกับ badminton-rank |
| `S3_BUCKET` | bucket แบบ private: prod `friend-trip-prod` / uat `friend-trip-uat` ถ้าไม่ตั้ง ช่องแนบรูปใบเสร็จจะถูกซ่อน |
| `LINE_CHANNEL_ID`, `LIFF_ID` | LINE Login channel และ LIFF app ของแต่ละ environment |
| `DEV_LOGIN` | `1` = เข้าด้วยชื่อแทน LINE ใช้ในเครื่องเท่านั้น ห้ามตั้งบน Render |

`.env` อยู่ใน `.gitignore` แล้ว ห้าม commit

## ฐานข้อมูล

DB ตัวนี้ใช้ร่วมกับโปรเจกต์อื่น ตารางจึงอยู่ใน schema ของแต่ละ env: prod `friendtrip_prod` / uat `friendtrip_uat` (ไม่มี prefix ชื่อตาราง เพราะ schema แยกให้แล้ว) — แอปรัน `SET search_path TO <DB_SCHEMA>` ทุก connection ใหม่ ตามมาตรฐานเดียวกับทุก webapp project (`~/.claude/skills/webapp-db`)

> 2026-12-11: ขึ้น prod แบบหลายทริปแล้ว ลบ schema `friendtrip` (ห้องเดียวเดิม) ทิ้ง ไม่ได้ย้ายข้อมูล
>
> 2026-12-10: เปลี่ยนชื่อโปรเจกต์ trip-vote → friend-trip และย้ายข้อมูลจาก schema `tripvote` มา `friendtrip` (copy + verify ครบ 7 ตาราง) — schema `tripvote` เก็บไว้เป็น backup จนกว่า Render ตัวใหม่จะใช้งานได้
>
> ตาราง `tripvote.tv_*` เดิม (backup ก่อนเปลี่ยนชื่อ) ถูกลบแล้ว (2026-12-09) — ข้อมูลจริงอยู่ในตารางใหม่ (`polls`, `options`, `votes`, ...)

| ตาราง | เก็บอะไร |
|---|---|
| `roles` | ตัวละคร 15 ตัว: ชื่อชาย/หญิง หน้าที่ จำนวนช่อง เปิด/ปิด ลำดับ (`sort` ตาม `roles.json`) คะแนนตายตัว `fixed_score` |
| `users`, `sessions` | บัญชี LINE (user ID, ชื่อ, รูป, tier) และ session cookie (เก็บแค่ hash) |
| `trips`, `trip_admins` | ทริป: รหัส ชื่อ `score_mode` (`fixed` / `random`) `score_range` รอบบิล · เจ้าของและแอดมินของทริป |
| `daily_scores` | คะแนนของแต่ละบทบาทในแต่ละวัน (เวลาไทย) |
| `players` | ผู้เล่นในทริป: บัญชี LINE ชื่อ เพศ บทบาท |
| `polls` | เรื่องที่โหวต: draft → open → closed เปิดได้ทีละเรื่อง |
| `options` | choice ของแต่ละเรื่อง พร้อมรูปที่อัปโหลด (เก็บเป็น `bytea`) |
| `votes` | โหวต เก็บสำเนาชื่อ บทบาท และคะแนน ณ ตอนโหวต ผลเก่าจึงไม่เปลี่ยน |
| `expenses` | รายการค่าใช้จ่าย: ชื่อ ยอด (สตางค์) คนจ่ายก่อน วิธีหาร คนเพิ่ม |
| `expense_shares` | ส่วนของแต่ละคนต่อรายการ (สตางค์) เก็บเป็นตัวเลขทุกแถวแม้หารเท่า |
| `bill_confirms` | ใครกด "ยืนยัน" บิลแล้ว ล้างทุกครั้งที่บิลเปลี่ยน |
| `bill_payments` | รายการโอนที่กด "จ่ายแล้ว" มีแถวเมื่อไร บิลแก้ไม่ได้ |

- `app/data/roles.json` ใช้ seed ตัวละครครั้งแรกเท่านั้น ถ้าแถวมีอยู่แล้วจะไม่เขียนทับ แก้ตัวละครหลังจากนั้นให้แก้ในแท็บแอดมิน
- ฟิลด์ `score` ใน `roles.json` ไม่ได้ใช้โหวตแล้ว คะแนนจริงมาจาก `daily_scores`
- migration อยู่ใน `schema.sql` และรันได้ซ้ำโดยไม่พัง ต้องการเพิ่มคอลัมน์ ให้ใช้ `ADD COLUMN IF NOT EXISTS`

## กติกาที่โค้ดบังคับไว้

- **ซ่อนข้อมูลจริง:** `/api/state` ไม่ส่งบทบาทหรือโหวตของคนอื่นจนกว่าเรื่องจะปิด และไม่ส่งข้อมูลของทริปอื่นเลย
- **กันชนกัน:** การสุ่มบทบาท การโหวต และการเปลี่ยนสถานะเรื่อง ล็อกแถวของทริปนั้นใน `trips` (`SELECT … FOR UPDATE`)
  ทำให้สองคนไม่ได้ช่องสุดท้ายซ้ำกัน และมีโหวตคนสุดท้ายแค่คนเดียวที่ปิดเรื่อง
- **ปิดเรื่องอัตโนมัติ:** ทุกคนในห้องโหวตครบ (อย่างน้อย 2 คน) ระบบปิดเรื่องและสรุปผลทันที
  แอดมินกด "ปิดโหวตตอนนี้" ได้ถ้ามีคนไม่ยอมโหวต
- **คะแนนรายวัน:** สุ่มใหม่ตอนเปิดเว็บครั้งแรกของวัน ถ้ามีเรื่องเปิดโหวตค้าง ใช้คะแนนเมื่อวานต่อ
- **บิล:** เงินเก็บเป็นสตางค์ (int) ยอดรายคนรวมเท่ายอดรวมเสมอ · เอาผู้เล่นออกไม่ได้ถ้ายังอยู่ในบิล (สลับบทบาทได้ตลอด)

## ทดสอบ

`tests/test_multitrip.py` ยิง API จริงกับ Supabase (เข้าระบบด้วย `DEV_LOGIN`) ทุกทริปที่เทสสร้างจะถูกลบเมื่อจบ

```bash
uv run pytest            # ใช้ DB_SCHEMA จาก .env (friendtrip_uat)
```

อย่าทดสอบใน schema ของ prod · `uv run pytest` รันได้เฉพาะ schema ที่ลงท้ายด้วย `_uat`, `_dev` หรือ `_test`

## Deploy ขึ้น Render

1. push repo ขึ้น GitHub
2. ใน Render เลือก **New → Blueprint** แล้วชี้มาที่ repo นี้ Render จะอ่าน `render.yaml`
3. ใส่ค่า `DB_HOST`, `DB_USER`, `DB_PASSWORD` และ S3 key ตอนสร้าง (`DB_PORT` และ `DB_NAME` ตั้งไว้ในไฟล์แล้ว)

- build: `pip install uv && uv sync --frozen --no-dev`
- start: `uv run --no-sync python -m app` (`app/__main__.py`: 0.0.0.0:$PORT, proxy headers, no reload when `RENDER` is set)

แพ็กเกจ Render แบบฟรีจะหลับเมื่อไม่มีคนใช้ คนแรกที่เปิดเว็บหลังจากนั้นต้องรอให้ server ตื่นสักพัก

## โครงสร้างไฟล์

```
app/
  main.py               API ทั้งหมด (`app.main:app`; start: `python -m app` → `__main__.py`)
  schema.sql            ตารางและ migration (idempotent)
  data/roles.json       seed ตัวละคร 15 ตัว
  static/index.html     หน้าเว็บ 4 แท็บ: โหวต / คิดเงิน / กติกา (ไอคอน i) / แอดมิน (ไอคอนเฟือง)
  static/css/tokens.css design tokens กลาง (theme `sticker`, ห้ามแก้ — ดู skill webapp-theme)
  static/images/        รูปตัวละคร {id}_m / {id}_f เป็น .webp (ใช้จริง) และ .png (ต้นฉบับ) — serve ที่ /images
  static/images/icons/  ไอคอน Home Screen + manifest
docs/
  spec/workflow.md      spec พฤติกรรม
  spec/bill.md          spec แท็บคิดเงิน
  spec/multi-trip.md    spec หลายทริป + LINE login
  spec/avoid-roles.md   spec เลือกบทที่ไม่อยากได้ก่อนสุ่ม
  spec/trip-tools.md    spec เครื่องมือเที่ยว
  spec/donate.md        spec สรุปทริป (บริจาค)
  ui/home-tools.html    mockup เครื่องมือเที่ยว
  ui/v0-draft.html      เดโมต้นแบบเดิม (อ้างอิงเท่านั้น)
  ui/avoid-roles.html   mockup หน้าเลือกบทที่ไม่อยากได้
render.yaml             Render blueprint
```
