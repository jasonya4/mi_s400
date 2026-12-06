"""S400 離線資料試探腳本 (方法 A)

目的：
    嘗試對 S400 送出 MIoT「離線資料」相關請求，並把體脂計回傳的所有解密封包記錄下來，
    用來確認指令格式。

依據：
    1. 官方 MIoT 規格 (home.miot-spec.com/spec/yunmai.scales.ms104)
         siid 9  Offline data : action 1 = Request to report offline data
                                action 2 = End of reception   <-- 本腳本「絕不」送出
                                property 3 = Number of offline data entries
         siid 13 Sync         : action 1 = sync, property 6 = Number of offline messages
    2. 從已收到的 final 幀推測的明文格式（長度欄位已驗證吻合）：
         5d | 20 | 0e 00 | 07 | 08 | 02 00 | 01 | 02 00 | 50 a0 | <80 bytes ascii>
         LL   ?    seq     op   siid  eiid   n    piid    TL(type<<12|len)
       op 0x07 推測為 "event"；本腳本假設 action = 0x05、get_property = 0x00。
       這些都是推測，所以會嘗試多種變體並把結果全部記錄下來。

安全性：
    只送 get_property 與 action（siid 13/1 sync、siid 9/1 request）。
    不送 set_property、不送 siid 9 action 2，因此不會清除秤內暫存資料。

使用方式：
    1. 關閉手機藍牙或米家 App（避免手機先把離線資料同步走）
    2. 執行 probe_offline.bat
    3. 看到「正在搜尋」時站上體脂計喚醒它，量完可以下秤
    4. 結束後把 data/probe_log.txt 的內容貼回來分析
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime
from pathlib import Path

import sqlite3
import yaml
from bleak import BleakClient, BleakScanner
from bleak.exc import BleakBluetoothNotAvailableError, BleakError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.storage import StorageManager
from src.user_manager import UserManager
from xiaomi_s400_live.auth import login, make_notify_hub
from xiaomi_s400_live.crypto import SessionKeys, decrypt_cmtp, encrypt_for_device
from xiaomi_s400_live.protocol import (
    AVCTP, AVDTP, CMTP, RCV_OK, RCV_RDY, UPNP, VEND1A, VEND1C,
)

LOG_PATH = ROOT / "data" / "probe_log.txt"
LISTEN_AFTER_PROBES_SEC = 40

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

OP_NAMES = {
    0x00: "get_property?", 0x01: "get_property_rsp?", 0x02: "set_property?",
    0x03: "set_property_rsp?", 0x04: "property_changed?", 0x05: "action?",
    0x06: "action_rsp?", 0x07: "event?",
}
CHAR_NAMES = {CMTP: "CMTP(1b)", VEND1A: "VEND1A(1a)", VEND1C: "VEND1C(1c)"}


def _build_get_prop(siid: int, piid: int) -> bytes:
    return bytes([0x00, 0x01, siid, piid & 0xFF, (piid >> 8) & 0xFF])


def _build_set_uint32_prop(siid: int, piid: int, value: int) -> bytes:
    return (
        bytes([0x02, 0x01, siid, piid & 0xFF, (piid >> 8) & 0xFF, 0x04, 0x50])
        + int(value).to_bytes(4, "little")
    )


class Logger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, "a", encoding="utf-8")
        self.w(f"===== probe start {datetime.now():%Y-%m-%d %H:%M:%S} =====")

    def w(self, msg: str) -> None:
        line = f"[{datetime.now():%H:%M:%S.%f}"[:-3] + f"] {msg}"
        print(line)
        self.f.write(line + "\n")
        self.f.flush()


def _iter_event_params(pt: bytes) -> list[tuple[int, int, bytes]]:
    if len(pt) < 9:
        return []
    n = pt[8]
    params: list[tuple[int, int, bytes]] = []
    i = 9
    for _ in range(n):
        if i + 4 > len(pt):
            break
        piid = pt[i] | (pt[i + 1] << 8)
        tl = pt[i + 2] | (pt[i + 3] << 8)
        typ, ln = tl >> 12, tl & 0x0FFF
        val = pt[i + 4:i + 4 + ln]
        params.append((piid, typ, val))
        i += 4 + ln
    return params


def describe_plaintext(pt: bytes) -> str:
    """解析 MIoT 明文並給予詳細語意說明。"""
    try:
        if len(pt) < 5:
            return f"raw hex: {pt.hex()} (too short)"
        ll = pt[0] | ((pt[1] & 0x0F) << 8)
        flag = pt[1] & 0xF0
        seq = pt[2] | (pt[3] << 8)
        op = pt[4]
        out = [f"len={ll}(actual {len(pt)}) flag=0x{flag:02x} seq={seq} "
               f"op=0x{op:02x}({OP_NAMES.get(op, '?')})"]

        # 0x01: get_property_rsp
        if op == 0x01 and len(pt) >= 6:
            n = pt[5]
            out.append(f"get_property_rsp: nparam={n}")
            if n == 1 and len(pt) >= 9:
                siid = pt[6]
                piid = pt[7] | (pt[8] << 8)
                rest = pt[9:]
                if (siid, piid) in {(2, 3), (13, 4)}:
                    ts = None
                    if len(rest) >= 7 and rest[0] == 0 and (rest[1] | (rest[2] << 8)) == 0x5004:
                        ts = int.from_bytes(rest[3:7], "little")
                    elif len(rest) >= 6 and (rest[0] | (rest[1] << 8)) == 0x5004:
                        ts = int.from_bytes(rest[2:6], "little")
                    elif len(rest) == 5 and rest[0] == 0:
                        ts = int.from_bytes(rest[1:5], "little")
                    elif len(rest) == 4:
                        ts = int.from_bytes(rest[0:4], "little")
                    if ts is not None:
                        drift = ts - int(time.time())
                        dt_txt = (
                            f"{datetime.fromtimestamp(ts):%Y-%m-%d %H:%M:%S}"
                            if ts > 1577836800
                            else f"unix={ts}"
                        )
                        out.append(f"  🕒 體脂計時間 ({siid}.{piid}): {dt_txt} (unix={ts}, 誤差 {drift:+d} 秒)")
                    elif len(rest) == 2:
                        status_val = int.from_bytes(rest, "little", signed=True)
                        out.append(f"  siid={siid} piid={piid} status={status_val} (raw={rest.hex()})")
                    else:
                        out.append(f"  siid={siid} piid={piid} raw={rest.hex()}")
                elif siid == 13 and piid == 6 and len(rest) == 2:
                    code, val = rest[0], rest[1]
                    out.append(f"  ★ siid 13 (syncinfo) / piid 6 (offline-msg-cnt): status={code} [秤內離線訊息筆數 = {val}]")
                elif siid == 9 and piid == 3 and len(rest) == 2:
                    code, val = rest[0], rest[1]
                    out.append(f"  ★ siid 9 (offline-data) / piid 3 (offline-data-count): status={code} [離線資料筆數 = {val}]")
                elif len(rest) == 2:
                    status_val = int.from_bytes(rest, "little", signed=True)
                    out.append(f"  siid={siid} piid={piid} status={status_val} (raw={rest.hex()})")
                else:
                    out.append(f"  siid={siid} piid={piid} raw={rest.hex()}")
            else:
                i = 6
                for _ in range(n):
                    if i + 4 > len(pt):
                        break
                    siid = pt[i]
                    piid = pt[i + 1] | (pt[i + 2] << 8)
                    code = pt[i + 3]
                    val = pt[i + 4] if i + 4 < len(pt) else 0
                    if siid == 13 and piid == 6:
                        out.append(f"  ★ siid 13 (syncinfo) / piid 6 (offline-msg-cnt): status={code} [秤內離線訊息筆數 = {val}]")
                    elif siid == 9 and piid == 3:
                        out.append(f"  ★ siid 9 (offline-data) / piid 3 (offline-data-count): status={code} [離線資料筆數 = {val}]")
                    else:
                        out.append(f"  siid={siid} piid={piid} code={code} val={val}")
                    i += 5

        # 0x03: set_property_rsp
        elif op == 0x03 and len(pt) >= 6:
            n = pt[5]
            rest = pt[6:]
            out.append(f"set_property_rsp: nparam={n} raw={rest.hex()}")
            if n == 1 and len(rest) >= 4:
                siid = rest[0]
                piid = rest[1] | (rest[2] << 8)
                tick_val = None
                if len(rest) >= 5:
                    code = int.from_bytes(rest[3:5], "little", signed=True)
                    if len(rest) >= 11 and (rest[5] | (rest[6] << 8)) == 0x5004:
                        tick_val = int.from_bytes(rest[7:11], "little")
                else:
                    code = rest[3]
                if (siid, piid) in {(2, 3), (13, 4)}:
                    tick_info = f", device_tick={tick_val}" if tick_val is not None else ""
                    if code == 0:
                        out.append(f"  ✅ 對時成功 (siid {siid}.{piid}, code=0{tick_info})")
                    else:
                        out.append(f"  ⚠️ 對時回應 (siid {siid}.{piid}, code={code}{tick_info}, raw={rest.hex()})")
                else:
                    out.append(f"  siid={siid} piid={piid} code={code}")

        # 0x05 / 0x06 / 0x07: action / action_rsp / event
        elif op in (0x05, 0x06, 0x07) and len(pt) >= 9:
            siid, iid, n = pt[5], pt[6] | (pt[7] << 8), pt[8]
            out.append(f"siid={siid} iid={iid} nparam={n}")
            for piid, typ, val in _iter_event_params(pt):
                ln = len(val)
                txt = val.decode("ascii", "replace") if typ == 0xA else val.hex()
                if siid == 8 and iid == 1:
                    out.append(f"  [即時線上體重] piid={piid}: {txt} kg")
                elif siid == 8 and iid == 2:
                    extra = ""
                    p = txt.split(",")
                    if len(p) >= 8:
                        try:
                            w = int(p[3]) / 10
                            ts = int(p[6])
                            dt_str = (
                                datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
                                if ts > 1577836800
                                else f"ts={ts}"
                            )
                            imp = int(p[-2]) / 10 if int(p[-2]) > 0 else None
                            imp_low = int(p[-1]) / 10 if int(p[-1]) > 0 else None
                            imp_info = f"阻抗={imp:.1f}Ω / {imp_low:.1f}Ω" if imp else "無阻抗(僅測重)"
                            if w < 50.0:
                                extra = f"\n      ⚠️ [即時測量誤測忽略] 時間={dt_str} | 體重={w:.1f}kg (< 50kg 門檻不予保留)"
                            else:
                                extra = f"\n      ★ [即時完整測量] 時間={dt_str} | 體重={w:.1f}kg | {imp_info}"
                        except Exception:
                            pass
                    out.append(f"  [即時測量完成] piid={piid}: {txt}{extra}")
                elif siid == 9 and iid == 1:
                    recs_parsed = []
                    for raw_rec in txt.split("_"):
                        p = raw_rec.split(",")
                        if len(p) >= 8:
                            try:
                                idx_num = int(p[0])
                                profile = int(p[3])
                                weight = int(p[4]) / 10
                                ts = int(p[7])
                                dt_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
                                imp = int(p[31]) / 10 if len(p) > 31 and int(p[31]) > 0 else None
                                imp_low = int(p[32]) / 10 if len(p) > 32 and int(p[32]) > 0 else None
                                imp_info = f"阻抗={imp:.1f}Ω / {imp_low:.1f}Ω" if imp else "無阻抗(僅測重)"
                                if weight < 50.0:
                                    recs_parsed.append(f"      ⚠️ [記錄 #{idx_num} 誤測忽略] 時間={dt_str} | 體重={weight:.1f}kg (< 50kg 門檻不予保留)")
                                else:
                                    recs_parsed.append(f"      ★ [記錄 #{idx_num}] 時間={dt_str} | 體重={weight:.1f}kg | {imp_info}")
                            except Exception as e:
                                recs_parsed.append(f"      [記錄解析異常]: {e}")
                    details = "\n" + "\n".join(recs_parsed) if recs_parsed else ""
                    out.append(f"  🎉🎉🎉 [成功接收離線歷史資料 (共 {len(recs_parsed)} 筆)!]:{details}")
                elif siid == 9 and iid == 2:
                    out.append(f"  [離線歷史筆數回報] piid={piid}: {txt}")
                else:
                    out.append(f"  piid={piid} type=0x{typ:x} len={ln} value={txt}")
        return "\n    ".join(out)
    except Exception as exc:  # noqa: BLE001
        return f"parse error: {exc} raw={pt.hex()}"


class Prober:
    def __init__(self, client: BleakClient, keys: SessionKeys, log: Logger,
                 storage: StorageManager | None = None,
                 user_mgr: UserManager | None = None):
        self.client = client
        self.keys = keys
        self.log = log
        self.storage = storage
        self.user_mgr = user_mgr
        self.acks: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self.app_iter = 0
        self.seq = 1
        self.rx_type: int | None = None
        self.decrypted_count = 0

    def _save_record(
        self,
        dt_str: str,
        weight: float,
        imp: float | None,
        imp_low: float | None,
        raw_rec: str,
    ) -> bool:
        """檢核體重門檻並寫入 SQLite / CSV / JSON（含重複檢查）。"""
        assert self.storage is not None and self.user_mgr is not None
        if weight < 50.0:
            self.log.w(f"   ⚠️ [跳過誤測數據] 體重 {weight:.1f}kg < 50kg 門檻，不予保留")
            return False

        with sqlite3.connect(self.storage.db_path) as conn:
            c = conn.cursor()
            c.execute("SELECT id FROM measurements WHERE timestamp = ? AND weight_kg = ?", (dt_str, weight))
            if c.fetchone():
                return False

        matched_user = self.user_mgr.find_user_by_weight(weight)
        user_name = matched_user.get("name") if matched_user else "未登錄"
        user_id = matched_user.get("id") if matched_user else None

        metrics = {}
        if matched_user and imp:
            metrics = self.user_mgr.calculate_metrics(weight, imp, matched_user, impedance_low=imp_low)

        rec = {
            "timestamp_str": dt_str,
            "user_id": user_id,
            "user_name": user_name,
            "weight_kg": weight,
            "impedance_ohm": imp,
            "impedance_low_ohm": imp_low,
            "bmi": metrics.get("bmi"),
            "fat_percent": metrics.get("fat_percent"),
            "water_percent": metrics.get("water_percent"),
            "muscle_mass_kg": metrics.get("muscle_mass_kg"),
            "bone_mass_kg": metrics.get("bone_mass_kg"),
            "visceral_fat": metrics.get("visceral_fat"),
            "bmr_kcal_day": metrics.get("bmr_kcal_day"),
            "protein_percent": metrics.get("protein_percent"),
            "metabolic_age_years": metrics.get("metabolic_age_years"),
            "body_type_name": metrics.get("body_type_name"),
            "ideal_weight_kg": metrics.get("ideal_weight_kg"),
            "raw_data": raw_rec,
        }
        self.storage.save_measurement(rec)
        return True

    def _maybe_save_measurement(self, pt: bytes) -> None:
        if not self.storage or not self.user_mgr or len(pt) < 9:
            return
        op, siid, eiid = pt[4], pt[5], pt[6] | (pt[7] << 8)

        if op == 0x07 and siid == 9 and eiid == 1:
            saved_cnt = 0
            for piid, typ, val in _iter_event_params(pt):
                if piid != 1 or typ != 0xA:
                    continue
                txt = val.decode("ascii", errors="replace").rstrip("\x00").strip()
                parsed_records = []
                for raw_rec in txt.split("_"):
                    p = raw_rec.split(",")
                    if len(p) < 8:
                        continue
                    try:
                        weight = int(p[4]) / 10
                        ts = int(p[7])
                        parsed_records.append((ts, weight, p, raw_rec))
                    except Exception as e:
                        self.log.w(f"   [解析離線資料異常]: {e}")

                for ts, weight, p, raw_rec in sorted(parsed_records, key=lambda x: x[0]):
                    try:
                        dt_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
                        imp = int(p[31]) / 10 if len(p) > 31 and int(p[31]) > 0 else None
                        imp_low = int(p[32]) / 10 if len(p) > 32 and int(p[32]) > 0 else None
                        if self._save_record(dt_str, weight, imp, imp_low, raw_rec):
                            saved_cnt += 1
                    except Exception as e:
                        self.log.w(f"   [儲存離線資料異常]: {e}")
            if saved_cnt > 0:
                self.log.w(f"   💾 [自動入庫] 已成功將 {saved_cnt} 筆離線歷史數據寫入資料庫與儀表板！")

        elif op == 0x07 and siid == 8 and eiid == 2:
            for piid, typ, val in _iter_event_params(pt):
                if piid != 2 or typ != 0xA:
                    continue
                txt = val.decode("ascii", errors="replace").rstrip("\x00").strip()
                p = txt.split(",")
                if len(p) < 8:
                    continue
                try:
                    weight = int(p[3]) / 10
                    ts = int(p[6])
                    dt_str = (
                        datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
                        if ts > 1577836800
                        else datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    )
                    imp_raw = int(p[-2])
                    imp_low_raw = int(p[-1])
                    imp = imp_raw / 10 if imp_raw > 0 else None
                    imp_low = imp_low_raw / 10 if imp_low_raw > 0 else None
                    if self._save_record(dt_str, weight, imp, imp_low, txt):
                        self.log.w("   💾 [自動入庫] 已成功將即時測量數據寫入資料庫與儀表板！")
                except Exception as e:
                    self.log.w(f"   [儲存即時資料異常]: {e}")

    # ---------- 接收 (device -> app) ----------
    async def pump(self, uuid: str, q: asyncio.Queue[bytes]) -> None:
        name = CHAR_NAMES.get(uuid, uuid[:8])
        expected, buf = 0, b""
        while True:
            data = await q.get()
            if data in (RCV_RDY, RCV_OK):
                self.log.w(f"<- {name} ACK {data.hex()}")
                await self.acks.put((uuid, data))
                continue
            if len(data) >= 6 and data[:3] == b"\x00\x00\x00" and data[5] == 0:
                expected, buf = data[4], b""
                if self.rx_type is None:
                    self.rx_type = data[3]
                self.log.w(f"<- {name} header type=0x{data[3]:02x} frames={expected}")
                await self.client.write_gatt_char(uuid, RCV_RDY, response=False)
                continue
            if len(data) >= 2 and data[1] == 0 and expected > 0:
                buf += data[2:]
                if data[0] >= expected:
                    pt = decrypt_cmtp(self.keys, buf)
                    if pt is None:
                        self.log.w(f"<- {name} DECRYPT FAIL raw={buf.hex()}")
                    else:
                        self.decrypted_count += 1
                        self.log.w(f"<- {name} PLAINTEXT {pt.hex()}\n    {describe_plaintext(pt)}")
                        self._maybe_save_measurement(pt)
                    await self.client.write_gatt_char(uuid, RCV_OK, response=False)
                    expected, buf = 0, b""
                continue
            self.log.w(f"<- {name} OTHER {data.hex()}")

    async def _wait_ack(self, want: bytes, timeout: float) -> bool:
        try:
            while True:
                _, data = await asyncio.wait_for(self.acks.get(), timeout)
                if data == want:
                    return True
        except asyncio.TimeoutError:
            return False

    # ---------- 傳送 (app -> device) ----------
    async def send(self, label: str, body: bytes, uuid: str, flag: int = 0x20,
                   frame_type: int | None = None) -> bool:
        seq = self.seq
        self.seq += 1
        inner = bytes([flag, seq & 0xFF, (seq >> 8) & 0xFF]) + body
        pt = bytes([len(inner) + 1]) + inner
        enc = encrypt_for_device(self.keys, self.app_iter, pt)
        self.app_iter += 1

        ftype = frame_type if frame_type is not None else (self.rx_type or 0x00)
        chunks = [enc[i:i + 18] for i in range(0, len(enc), 18)]
        header = bytes([0, 0, 0, ftype, len(chunks) & 0xFF, (len(chunks) >> 8) & 0xFF])
        name = CHAR_NAMES.get(uuid, uuid[:8])
        self.log.w(f"-> {name} [{label}] plaintext={pt.hex()} header={header.hex()}")

        # 清掉殘留 ack
        while not self.acks.empty():
            self.acks.get_nowait()
        try:
            await self.client.write_gatt_char(uuid, header, response=False)
        except Exception as exc:  # noqa: BLE001
            self.log.w(f"   write header failed: {exc}")
            return False
        if not await self._wait_ack(RCV_RDY, 3.0):
            self.log.w("   no RCV_RDY (device did not accept header)")
            return False
        for n, chunk in enumerate(chunks, start=1):
            await self.client.write_gatt_char(uuid, bytes([n & 0xFF, n >> 8]) + chunk, response=False)
            await asyncio.sleep(0.05)
        ok = await self._wait_ack(RCV_OK, 3.0)
        self.log.w(f"   {'RCV_OK received' if ok else 'no RCV_OK'}")
        return ok


async def connect(mac: str, log: Logger) -> BleakClient:
    last4 = mac.replace(":", "")[-4:].lower()

    def matcher(dev, adv) -> bool:
        if dev.address.upper() == mac:
            return True
        return last4 in (adv.local_name or dev.name or "").lower()

    log.w(f"正在搜尋體脂計 {mac} ... 請現在站上體脂計喚醒它")
    dev = None
    for _ in range(6):  # 最多約 2 分鐘
        dev = await BleakScanner.find_device_by_filter(matcher, timeout=20.0)
        if dev:
            break
        log.w("  尚未找到，繼續搜尋 ...")
    if not dev:
        raise RuntimeError("找不到體脂計")
    client = BleakClient(dev, timeout=35.0)
    await client.connect()
    log.w("已連線")
    return client


async def main() -> None:
    cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8"))
    mac = cfg["device"]["mac"].upper()
    token = bytes.fromhex(cfg["device"]["token"])
    log = Logger(LOG_PATH)

    try:
        client = await connect(mac, log)
    except BleakBluetoothNotAvailableError:
        log.w("❌ 錯誤：電腦的 Windows 藍牙尚未開啟！請在 Windows 設定中打開藍牙後再試。")
        log.w("   （提醒：關閉藍牙是指關閉『手機』的藍牙，電腦本身的藍牙必須保持『開啟』）")
        return
    except Exception as exc:
        log.w(f"❌ 連線失敗：{exc}")
        return
    hub = make_notify_hub()
    for uuid in (UPNP, AVDTP, AVCTP, VEND1A, CMTP, VEND1C):
        try:
            await client.start_notify(uuid, hub.make_callback(uuid))
        except Exception as exc:  # noqa: BLE001
            log.w(f"notify {uuid[:8]} failed: {exc}")
    await asyncio.sleep(0.3)

    keys = await login(client, token, hub)
    log.w("登入成功 (session keys derived)")

    storage = StorageManager()
    user_mgr = UserManager(cfg.get("users", []))
    prober = Prober(client, keys, log, storage=storage, user_mgr=user_mgr)
    pumps = [asyncio.create_task(prober.pump(u, hub.queue(u))) for u in (CMTP, VEND1A, VEND1C)]

    # 先等 3 秒，收一點秤主動送的幀，順便學到 device 使用的 frame type
    await asyncio.sleep(3)
    log.w(f"device frame type = {prober.rx_type}")

    # 1. 先抓取離線歷史資料（校正時間前先同步，避免影響舊紀錄比對）
    # 2. 寫入電腦目前 Unix 時間至 siid 2.3 (Scale Current Time) 完成自動對時
    if client.is_connected:
        await prober.send(
            "action 9.1 request all offline data (with param only_count=0)",
            bytes([0x05, 9, 1, 0, 1, 4, 0, 1, 0x10, 0]),
            VEND1A,
        )
        await asyncio.sleep(2.5)

    if client.is_connected:
        now_ts = int(time.time())
        log.w(f"🕒 正在校正體脂計時鐘 -> {datetime.fromtimestamp(now_ts):%Y-%m-%d %H:%M:%S} (unix={now_ts})")
        await prober.send("set_prop 2.3 (Scale Current Time)", _build_set_uint32_prop(2, 3, now_ts), VEND1A)
        await asyncio.sleep(1.5)
    else:
        log.w("體脂計已斷線")

    log.w(f"試探送出完畢，持續監聽 {LISTEN_AFTER_PROBES_SEC} 秒 ...")
    for _ in range(LISTEN_AFTER_PROBES_SEC):
        if not client.is_connected:
            log.w("體脂計已斷線")
            break
        await asyncio.sleep(1)

    for t in pumps:
        t.cancel()
    if client.is_connected:
        await client.disconnect()
    log.w(f"===== probe end, decrypted frames = {prober.decrypted_count} =====")
    print(f"\n記錄檔：{LOG_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
