# Runbook: ย้าย KROSS Highlight API จาก Tunnel ไป Cloudflare Worker

ทำตามลำดับ ทุกขั้นมีวิธีตรวจผลก่อนไปขั้นต่อไป
**ไม่มีขั้นไหนลบ DNS, tunnel, ไฟล์ R2 หรือข้อมูล Firestore**

- เครื่อง Mac (dev) ใช้ path `~/Documents/GitHub/cameraSystem`
- เครื่องสาขา (Windows) ใช้ path `C:\KrossReplay\cameraSystem`

| ตัวแปรที่ใช้ในเอกสาร | ค่า |
|---|---|
| `$NEW` | `https://kross-highlight-api.<subdomain>.workers.dev` (ได้หลังขั้นที่ 4) |
| `$OLD` | `https://api.krosshighlight.com` |
| `$KEY` | API key ที่แอปใช้อยู่ตอนนี้ |

> **zsh บน Mac:** ถ้าพิมพ์คำสั่งเอง zsh จะไม่ถือ `#` ท้ายบรรทัดเป็น comment แต่ส่งเป็น argument แทน
> ให้รัน `setopt interactivecomments` ครั้งเดียวก่อนเริ่ม (บรรทัดคำสั่งในเอกสารนี้ไม่มี comment ต่อท้ายแล้ว)

---

## 0. เตรียมตัว (Mac)

```bash
cd ~/Documents/GitHub/cameraSystem
git checkout -b feat/central-worker
git add .gitignore .env.example app/main.py worker
git commit -m "Central Cloudflare Worker API + branch dual-write ingest"
git push -u origin feat/central-worker

cd worker
npm install
npx wrangler login
```

**เก็บค่าคีย์เดิมจากเครื่องอ่อนนุชไว้ก่อน** ใน `C:\KrossReplay\cameraSystem\.env` มีค่า `API_KEY`, `TEST_API_KEY` และ `PARTNER_API_KEYS`
ต้องใส่คีย์ชุดเดิมเข้า Worker ด้วย แอปจะได้ไม่ต้องเปลี่ยนคีย์

---

## 1. สร้าง D1

```bash
npx wrangler d1 create kross-clips
```
คัดลอก `database_id` ที่ได้ไปใส่แทน `REPLACE_WITH_D1_DATABASE_ID` ใน `worker/wrangler.toml` แล้ว commit (ค่านี้ไม่ใช่ความลับ)

## 2. Migration

```bash
npm run migrate:remote
npx wrangler d1 execute kross-clips --remote \
  --command "SELECT name FROM sqlite_master WHERE type IN ('table','index') ORDER BY name"
```
✅ ต้องเห็นตาราง `clips` และ index 3 ตัว (`idx_clips_*`)

## 3. Secrets

**3.1 สร้าง R2 token ใหม่สำหรับ Worker โดยเฉพาะ**
- ไปที่ Dashboard → R2 → Manage API tokens → Create token
- ตั้งสิทธิ์ **Object Read only** เฉพาะ bucket `kross-clips` (Worker ใช้แค่เซ็นลิงก์ดาวน์โหลด)
- token นี้แยกจากของเครื่องสาขา เพิกถอนแยกกันได้

**3.2 สร้าง token ของแต่ละสาขา** รันคำสั่งนี้หนึ่งครั้งต่อหนึ่งสาขา
```bash
openssl rand -hex 32
```

**3.3 ใส่ secret** แต่ละคำสั่งจะให้วางค่า ไม่มีอะไรถูกเก็บลงไฟล์
```bash
npx wrangler secret put R2_ACCESS_KEY_ID
npx wrangler secret put R2_SECRET_ACCESS_KEY
npx wrangler secret put API_KEYS
npx wrangler secret put INGEST_TOKENS
npx wrangler secret list
```
ค่าที่วางให้แต่ละตัว (JSON บรรทัดเดียว):
- `API_KEYS` = `{"legacy":"<คีย์ปัจจุบันจาก .env อ่อนนุช>","kross-app":"<คีย์ใหม่จาก openssl rand -hex 32>"}`
  - `legacy` ทำให้แอปที่ใช้คีย์เดิมยังเรียกได้ทันทีหลังสลับ
  - `kross-app` คือคีย์ใหม่ที่จะให้แอปเปลี่ยนไปใช้ จากนั้นค่อยถอด `legacy` ออก
  - ถ้า `.env` อ่อนนุชมี `PARTNER_API_KEYS` ด้วย ให้ใส่แยกชื่อละตัว เช่น `"partner-1":"..."` ไม่อย่างนั้น partner จะได้ 401
- `INGEST_TOKENS` = `{"onnut":"<token อ่อนนุช>"}` และเพิ่ม `"asoke":"..."` ตอนเปิดสาขาใหม่
- ถ้า wrangler ถามว่า *"There doesn't seem to be a Worker called kross-highlight-api… create?"* ให้ตอบ **Y**
- ✅ `secret list` ต้องแสดงครบ 4 ชื่อ

## 4. Deploy ไปที่ workers.dev

```bash
npm run deploy
curl -s -i -H "Authorization: Bearer $KEY" "$NEW/api/status" | grep -iE '^HTTP|x-served-by|ok'
curl -s "$NEW/v1/clips"
```
- จดค่า URL `https://kross-highlight-api.<subdomain>.workers.dev` ที่ `npm run deploy` แสดง ไว้เป็น `$NEW`
- คำสั่ง curl ตัวที่สองต้องได้ `401 {"error":"A valid API key is required"}`
- ✅ ต้องได้ `200` + `x-served-by: kross-worker`
- **`api.krosshighlight.com` ยังวิ่งไป tunnel เหมือนเดิม**
- cron อยู่ในโหมด dry-run จึงไม่ลบอะไร

## 5. Backfill (dry-run ก่อน)

**5.1 Dry-run** อ่าน Firestore อย่างเดียว ยังไม่เขียน D1
```bash
cd ~/Documents/GitHub/cameraSystem
.venv/bin/python worker/scripts/backfill.py
open worker/backfill-out/overwritten.csv
```
ตรวจตัวเลข **Rows to migrate** และรายการ **Overwritten (NOT migrated)** คือเอกสารเก่าที่ไฟล์บน R2 ถูกคลิปใหม่ทับไปแล้ว

**5.2 เขียนลง D1 จริง**
```bash
cd worker
npx wrangler d1 execute kross-clips --remote --file backfill-out/backfill.sql
npx wrangler d1 execute kross-clips --remote --command "SELECT club, COUNT(*) n FROM clips GROUP BY club"
```
✅ จำนวนแถวต้องเท่ากับ *Rows to migrate*

## 6. อัปเดตเครื่องสาขา (อ่อนนุช, Windows)

PowerShell (Run as Administrator):
```powershell
cd C:\KrossReplay\cameraSystem
Copy-Item .env C:\KrossReplay\env-backup-YYYYMMDD.txt
git fetch origin
git checkout feat/central-worker
notepad .env
```
เพิ่ม 3 บรรทัดนี้ใน `.env`:
```
KROSS_API_URL=https://kross-highlight-api.<subdomain>.workers.dev
KROSS_INGEST_TOKEN=<token อ่อนนุช จากข้อ 3.2>
BRANCH_CLEANUP_ENABLED=0
```
- ตรวจว่า `branch.id` ใน `config.yaml` คือ `onnut` ให้ตรงกับชื่อใน `INGEST_TOKENS`
- ใช้ URL ของ workers.dev ต่อไปแม้หลังสลับ DNS แล้ว เพื่อให้การส่งข้อมูลไม่ขึ้นกับการ route

```powershell
.venv\Scripts\pip install -r requirements.txt   # httpx มีอยู่แล้ว ใส่ไว้กันพลาด
nssm stop KrossCloudflareTunnel
nssm stop KrossApiGateway
nssm restart KrossReplay
nssm start KrossApiGateway
nssm start KrossCloudflareTunnel
Invoke-RestMethod http://localhost:8000/api/status
```
- เครื่องนี้ต้องหยุด tunnel และ gateway ก่อน แล้วค่อย restart `KrossReplay` จากนั้นเปิดสองตัวนั้นกลับตามลำดับ
- tunnel อาจขึ้น `SERVICE_RUNNING` แต่ยังไม่ต่อกับ Cloudflare (API เก่าตอบ error 1033) ให้ตรวจจาก Mac ด้วย
  `curl -s -o /dev/null -w '%{http_code}\n' https://api.krosshighlight.com/v1/clips` ต้องได้ `401`
  ถ้าได้ `530` หรือเห็น 1033 ให้รัน `nssm restart KrossCloudflareTunnel` แล้วตรวจอีกครั้ง
✅ ต้องได้ `ingestEnabled : True` และ `ingestPending : 0`

**ห้ามหยุด service** `KrossApiGateway` และ `KrossCloudflareTunnel` เพราะเป็นทางสำหรับ rollback

**ทดสอบ:** กดปุ่มที่คอร์ทหนึ่งครั้ง แล้วรอประมาณ 1 นาที
- log อยู่ที่ `logs\KrossReplay.log` หรือ `logs\server.log` (แล้วแต่ตัวติดตั้ง) ต้องมีบรรทัด `ingest <id>: registered with central API`
- `Get-ChildItem ingest_queue` ต้องว่าง
- ต้องเห็นคลิปเดียวกัน (id เดียวกัน) ทั้งใน `$OLD` และ `$NEW`

**ปิดช่องว่างข้อมูล:** รัน 5.1 และ 5.2 อีกรอบ เพื่อเก็บคลิปที่เกิดระหว่างขั้น 5 กับ 6
รันซ้ำได้ปลอดภัย เพราะแถวที่มีอยู่แล้วจะไม่ถูกทับ

## 7. เทียบ API เก่ากับใหม่ (Mac)

```bash
cd ~/Documents/GitHub/cameraSystem
OLD=https://api.krosshighlight.com NEW=$NEW KEY=$LEGACY bash worker/scripts/compare.sh
```
หรือระบุช่วงเวลาที่มีคลิปแน่ๆ:
```bash
OLD=... NEW=... KEY=... bash worker/scripts/compare.sh \
  '/v1/clips?club=onnut&court=1&from=2026-11-30T10:00:00%2B07:00&to=2026-11-30T22:00:00%2B07:00'
```

| ผลที่ได้ | ความหมาย |
|---|---|
| `SAME` | เหมือนกันทุกฟิลด์ (URL เทียบแค่ว่ามีหรือไม่มี เพราะลายเซ็นต่างกันทุกครั้ง) |
| `DIFF` ที่ `start_at`/`end_at` ห่างกันไม่กี่วินาที | ✔ ตั้งใจ: คลิปตั้งแต่ P0 ใช้เวลาจบจริง (`recordedEndAt`) |
| `DIFF` ที่ฝั่ง `$NEW` ขาดบางคลิป | ✔ ถ้า id อยู่ใน `overwritten.csv` (ไฟล์ถูกทับไปแล้ว) |
| `DIFF` ที่ `next_cursor` เมื่อ `limit` > 200 | ✔ ตั้งใจ: จำกัดหน้าละ 200 แอปทำงานปกติด้วยการไล่ cursor |
| HEAD `501` / `200 kross-worker` | ✔ เก่าตอบ 501 ใหม่ตอบ 200 |
| ลิงก์วิดีโอได้ `206 video/mp4` | ✔ เปิดเล่นได้จริง |

ทางเลือกเพิ่มเติม: ใน Postman เปลี่ยน `base_url` ใน collection *Kross Highlights API* เป็น `$NEW` แล้วรันทุก request

**→ แจ้งผลให้ตรวจก่อน แล้วค่อยไปขั้น 8**

## 8. สลับ `api.krosshighlight.com` ไปที่ Worker

ใช้ **Worker Route** ซึ่ง CNAME ของ tunnel `kross-api` จะยังอยู่ครบ ไม่ต้องลบอะไรเลย

1. ใน `worker/wrangler.toml` เอา comment ออกจากบรรทัดนี้:
   ```toml
   routes = [{ pattern = "api.krosshighlight.com/*", zone_name = "krosshighlight.com" }]
   ```
2. Deploy และตรวจ:
   ```bash
   cd worker && npm run deploy
   curl -s -I -H "Authorization: Bearer $KEY" "https://api.krosshighlight.com/api/status" | grep -iE '^HTTP|x-served-by'
   ```
   ✅ ต้องได้ `200` + `x-served-by: kross-worker` (มีผลภายในไม่กี่วินาที)
3. เปิดแอป KROSS แล้วดูคลิปของวันนี้ว่าเล่นได้
4. เปิดการลบคลิปหมดอายุ หลังจากเห็นผล dry-run อย่างน้อย 1 รอบ (03:00 น.) ใน `npx wrangler tail` หรือ Dashboard → Workers → kross-highlight-api → Logs และรายการที่จะลบดูถูกต้อง:
   - แก้ `CLEANUP_DRY_RUN = "false"` ใน `wrangler.toml`
   - รัน `npm run deploy`
   - ข้อสำคัญ: ตั้งแต่ขั้น 6 เป็นต้นมาไม่มีเครื่องไหนลบคลิปเลย อย่าปล่อยค้างไว้นานเกินไม่กี่วัน
5. Commit `wrangler.toml` แล้ว merge `feat/central-worker` เข้า `main`

## 9. Rollback (กลับไปใช้ tunnel)

**ใช้เวลาไม่ถึง 1 นาที และไม่ต้องแตะ DNS**

1. ถอด route ออก ทำวิธีใดวิธีหนึ่ง:
   - **ทาง CLI:** ใส่ comment ที่บรรทัด `routes = [...]` ใน `wrangler.toml` แล้วรัน `npm run deploy`
   - **ทาง Dashboard:** Workers → kross-highlight-api → Settings → Domains & Routes → ลบ route `api.krosshighlight.com/*`
2. ตรวจ:
   ```bash
   curl -s -I -H "Authorization: Bearer $KEY" "https://api.krosshighlight.com/v1/clips" | grep -iE '^HTTP|x-served-by'
   ```
   ✅ ต้องได้ `HTTP 501` (HEAD ของ server เก่า) และ**ไม่มี** `x-served-by` แปลว่า tunnel ตอบแล้ว
3. ที่เครื่องอ่อนนุช ตรวจว่า service ของ tunnel ทำงานอยู่:
   ```powershell
   nssm status KrossApiGateway
   nssm status KrossCloudflareTunnel
   ```
   ต้องเป็น `SERVICE_RUNNING` แต่แค่นั้นไม่พอ ถ้าข้อ 2 ได้ `530` หรือ error 1033 แปลว่า tunnel ยังไม่ต่อ ให้รัน `nssm restart KrossCloudflareTunnel` แล้วตรวจข้อ 2 อีกครั้ง
4. **ข้อมูลไม่หาย:** เครื่องสาขาเขียนทั้ง Firestore และ D1 อยู่แล้ว API เก่าจึงมีคลิปครบ ไม่ต้องแก้อะไรที่เครื่องสาขา
5. **ถ้า rollback นานเกิน 1 วัน:**
   - ตั้ง `BRANCH_CLEANUP_ENABLED=1` ที่**เครื่องอ่อนนุชเครื่องเดียว** แล้ว `nssm restart KrossReplay` เพื่อให้ Firestore ถูกลบคลิปหมดอายุตามเดิม
   - ตั้ง `CLEANUP_DRY_RUN = "true"` ใน Worker แล้ว deploy เพื่อให้มีตัวลบเพียงตัวเดียว
6. **กลับมาใช้ Worker อีกครั้ง:** ทำขั้น 8 ใหม่ ไม่ต้อง backfill เพราะ D1 ได้รับข้อมูลจาก ingest ตลอด

---

## หลังใช้งานจริงเสถียรแล้ว (ยังไม่ต้องทำ ถามก่อนทุกข้อ)
- เอาการเขียน Firestore ออกจาก `app/main.py`
- หยุดและถอนการติดตั้ง `KrossApiGateway` / `KrossCloudflareTunnel` แล้วลบ tunnel `kross-api` และ CNAME
- ลบข้อมูลใน Firestore collection `kross_highlight`
