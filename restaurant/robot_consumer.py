"""
WebSocket consumer for waiter robots.

Connection:  ws/robots/<robot_id>/?token=<ROBOT_API_TOKEN>
Each robot is placed in its own group (robot_<robot_id>) and can only ever
receive commands addressed to that robot_id. Inbound messages are status
reports / acknowledgements for commands previously sent to that robot.

Auth: a shared secret ROBOT_API_TOKEN from settings (env in production), plus
the URL robot_id must match the token's robot scope. If no token is configured,
connections are rejected (fail closed).
"""

import hmac
from datetime import datetime, timezone as dt_timezone

from channels.generic.websocket import AsyncJsonWebsocketConsumer
from channels.db import database_sync_to_async

from django.conf import settings
from django.core.exceptions import ValidationError

from .events import robot_group_name
from . import mission_statuses as mission_status
from .error_logs import record_system_error
from .models import Mission


# Progress of a single movement command, as reported by the robot. A robot may
# send several reports for the *same* command_id (accepted -> in_progress ->
# completed); only a report that moves the command forward is a fresh one. A
# repeat of the same stage, or a report after a terminal stage, is a duplicate.
_REPORT_RANK = {
    "sent": 0,
    "accepted": 1, "received": 1,
    "in_progress": 2, "moving": 2, "started": 2,
    "completed": 3, "delivered": 3, "done": 3,
    "rejected": 3, "failed": 3, "error": 3,
    "timeout": 3, "disconnected": 3,
}
_TERMINAL_REPORTS = frozenset({
    "completed", "delivered", "done", "rejected", "failed", "error",
    "timeout", "disconnected",
})


class RobotConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        self.robot_id = self.scope["url_route"]["kwargs"]["robot_id"]
        if not self._authenticate():
            await self.close(code=4401)
            return
        self.group_name = robot_group_name(self.robot_id)
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()
        await self.send_json({"event": "connected", "robot_id": self.robot_id})

    def _authenticate(self):
        expected = getattr(settings, "ROBOT_API_TOKEN", "")
        if not expected:
            return False
        token = self.scope.get("query_string", b"").decode().strip()
        # Accept ?token=... or a bare token in the query string.
        if token.startswith("token="):
            token = token.split("=", 1)[1]
        return hmac.compare_digest(token, str(expected))

    async def disconnect(self, close_code):
        if hasattr(self, "group_name"):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def robot_command(self, event):
        """Forward a movement command to this robot only."""
        await self.send_json({"event": "command", "command": event["command"]})

    async def receive_json(self, content, **kwargs):
        """Handle robot status/ack reports."""
        try:
            await self._handle_inbound(content, **kwargs)
        except Exception as exc:
            # ثبت خطا در SystemErrorLog؛ سپس همان رفتار قبلی (بالا رفتن
            # استثنا و بسته‌شدن اتصال) بدون تغییر حفظ می‌شود.
            await self._record_error(
                level="ERROR",
                code="websocket_receive_failed",
                message=f"{type(exc).__name__}: {exc}",
            )
            raise

    async def _handle_inbound(self, content, **kwargs):
        event = content.get("event") or content.get("type")
        if event in ("ack", "status", "reject", "completed"):
            command_id = content.get("command_id")
            status = (content.get("status") or event).lower()
            await self._handle_ack(command_id, status, content)
        elif event in ("cancel_ack", "cancel_rejected"):
            # پاسخ ربات به فرمان CANCEL (آیتم ۴۷): از همان مسیر _handle_ack
            # میگذرد تا اگر command_id با cancel_command_id هم خوان بود،
            # به بخش لغو برود؛ در غیر این صورت بهعنوان گزارش نامعتبر رد میشود.
            command_id = content.get("command_id")
            status = content.get("status") or (
                "accepted" if event == "cancel_ack" else "rejected"
            )
            await self._handle_ack(command_id, str(status).lower(), content)
        elif event == "ping":
            await self.send_json({"event": "pong"})

    async def _reject(self, code, message, mission_uid=""):
        """
        پاسخ خطا به ربات (همان JSON قبلی) + ثبت WARNING در SystemErrorLog.
        """
        await self._record_error(
            level="WARNING",
            code=code,
            message=message or code,
            mission_uid=mission_uid or "",
        )
        await self.send_json({"event": "error", "code": code})

    @database_sync_to_async
    def _record_error(self, *, level, code, message, mission_uid=""):
        """ثبت خطای لایهٔ WebSocket در SystemErrorLog (fail-open)."""
        robot_id = getattr(self, "robot_id", "") or ""
        record_system_error(
            level=level,
            source="websocket",
            code=code,
            message=message,
            mission_uid=mission_uid or "",
            robot_id=robot_id,
            path=f"ws/robots/{robot_id}",
        )

    async def _handle_ack(self, command_id, status, content):
        from .robot_transport import (
            WrongCommandIdError, DuplicateResponseError, get_robot_transport,
        )

        mission_uid = content.get("mission_id") or content.get("mission_uid")
        if not mission_uid:
            await self._reject(
                "missing_mission_id", "گزارش ربات شناسهٔ مأموریت ندارد."
            )
            return

        mission = await self._get_mission(mission_uid)
        if mission is None:
            await self._reject(
                "mission_not_found",
                "مأموریت موردنظر پیدا نشد.",
                mission_uid=mission_uid,
            )
            return

        # Robot may only report on its own mission.
        if str(mission.robot_id or "") != self.robot_id:
            await self._reject(
                "robot_scope_violation",
                "ربات فقط می‌تواند دربارهٔ مأموریت خودش گزارش دهد.",
                mission_uid=str(mission.mission_uid),
            )
            return

        transport = get_robot_transport()

        # پاسخ مربوط به فرمان CANCEL است (نه فرمان حرکت).
        cancel_command_id = str(getattr(mission, "cancel_command_id", "") or "")
        if cancel_command_id and str(command_id) == cancel_command_id:
            await self._handle_cancel_ack(transport, mission, command_id, status, content)
            return

        # پاسخ دیرهنگام پس از Timeout (آیتم ۵۳): فرمان قبلاً timeout شده و
        # مأموریت failed است، اما ربات همان command_id را گزارش میکند. این
        # پاسخ واقعی است (فرمان به ربات رسیده بود) و باید وضعیت واقعی را
        # اصلاح کند؛ بهعنوان duplicate رد نمیشود. فقط برای همان
        # last_command_id مجاز است تا گزارش مأموریت دیگری اعمال نشود.
        late_report = (
            mission.status == mission_status.STATUS_FAILED
            and str(getattr(mission, "ack_status", "") or "") == "timeout"
            and str(command_id or "")
            == str(getattr(mission, "last_command_id", "") or "")
        )

        previous = transport.outcome_for(mission_uid)
        if previous is not None:
            if str(previous.command_id) != str(command_id):
                await self._reject(
                    "wrong_command_id",
                    "command_id با فرمان قبلی همخوانی ندارد.",
                    mission_uid=mission_uid,
                )
                return
            # «sent» = فرمان فرستاده شده اما هنوز تأییدنشده ⇒ تأییدِ اولیهٔ ربات.
            # گزارش بعدی برای همان command_id فقط زمانی معتبر است که مرحلهٔ
            # فرمان را جلو ببرد (accepted → in_progress → completed). تکرار
            # همان مرحله یا گزارش پس از وضعیت نهایی، پاسخ تکراری است.
            prev_status = str(previous.status or "sent").lower()
            new_status = str(status or "").lower()
            prev_rank = _REPORT_RANK.get(prev_status, 0)
            new_rank = _REPORT_RANK.get(new_status)
            is_progress = new_rank is not None and new_rank > prev_rank
            if (prev_status in _TERMINAL_REPORTS or not is_progress) and not late_report:
                await self._reject(
                    "duplicate_response",
                    "پاسخ تکراری برای همین مأموریت.",
                    mission_uid=mission_uid,
                )
                return

        outcome = transport.acknowledge(
            command_id=command_id, robot_id=self.robot_id, status=status,
            error_code=content.get("error_code"),
            error_message=content.get("error_message"),
        )
        if hasattr(transport, "record_for_mission"):
            transport.record_for_mission(mission_uid, outcome)

        new_status = self._map_status(status, outcome)
        if new_status and (
            mission_status.can_transition(mission.status, new_status)
            or late_report
        ):
            await self._update_mission(
                mission_uid, new_status, self.robot_id, late=late_report,
            )
        elif outcome.received:
            # فرمان رسید ولی مرحلهٔ جدیدی در چرخه نیست (مثلاً accepted روی
            # مأموریت assigned). تأیید باید در دیتابیس ثبت شود تا صف، این
            # مأموریت را «تأییدنشده» نداند و برایش timeout نسازد.
            await self._mark_ack(mission_uid)

        await self.send_json({
            "event": "ack_received", "command_id": str(command_id),
            "status": status, "mission_status": new_status,
        })

    async def _handle_cancel_ack(self, transport, mission, command_id, status, content):
        """پردازش پاسخ ربات برای فرمان لغو (CANCEL)."""
        mission_uid = str(mission.mission_uid)
        previous = transport.cancel_outcome_for(mission_uid)
        if previous is not None:
            prev_status = str(previous.status or "sent").lower()
            new_status = str(status or "").lower()
            prev_rank = _REPORT_RANK.get(prev_status, 0)
            new_rank = _REPORT_RANK.get(new_status)
            is_progress = new_rank is not None and new_rank > prev_rank
            if prev_status in _TERMINAL_REPORTS or not is_progress:
                await self._reject(
                    "duplicate_response",
                    "پاسخ تکراری برای فرمان لغو.",
                    mission_uid=mission_uid,
                )
                return

        outcome = transport.acknowledge(
            command_id=command_id, robot_id=self.robot_id, status=status,
            error_code=content.get("error_code"),
            error_message=content.get("error_message"),
        )
        if hasattr(transport, "record_cancel_outcome"):
            transport.record_cancel_outcome(mission_uid, outcome)

        accepted = bool(outcome.received and outcome.accepted)
        if accepted:
            new_status = await self._confirm_cancel(
                mission_uid, content.get("error_message") or "",
            )
        else:
            await self._fail_cancel(
                mission_uid, content.get("error_message") or "",
            )
            new_status = None

        await self.send_json({
            "event": "ack_received", "command_id": str(command_id),
            "status": status, "mission_status": new_status,
            "cancel": True, "cancel_confirmed": accepted,
        })

    @database_sync_to_async
    def _confirm_cancel(self, mission_uid, fallback_message=""):
        """تأیید لغوِ توسط ربات → وضعیت نهایی cancelled."""
        from django.utils import timezone

        try:
            mission = Mission.objects.get(mission_uid=mission_uid)
        except Mission.DoesNotExist:
            return None

        if mission.status in mission_status.FINAL_STATUSES:
            # مأموریت قبلاً به وضعیت نهایی رسیده؛ لغو دیگر قابل اعمال نیست.
            Mission.objects.filter(pk=mission.pk).update(cancel_status="failed")
            mission.cancel_status = "failed"
            return mission.status

        now = timezone.now()
        Mission.objects.filter(pk=mission.pk).update(
            status=mission_status.STATUS_CANCELLED,
            cancel_status="confirmed",
            cancel_confirmed_at=now,
            completed_at=now,
            next_attempt_at=None,
            error_type="",
            error_message=mission.cancel_reason or fallback_message,
        )
        mission.status = mission_status.STATUS_CANCELLED
        mission.cancel_status = "confirmed"
        return mission.status

    @database_sync_to_async
    def _fail_cancel(self, mission_uid, message=""):
        """رد لغو توسط ربات → مأموریت در وضعیت قبلی میماند."""
        try:
            mission = Mission.objects.get(mission_uid=mission_uid)
        except Mission.DoesNotExist:
            return
        Mission.objects.filter(pk=mission.pk).update(cancel_status="failed")
        mission.cancel_status = "failed"
        if message:
            self._record_error(
                level="WARNING",
                code="cancel_rejected",
                message=str(message),
                mission_uid=mission_uid,
            )

    @staticmethod
    def _map_status(status, outcome):
        s = str(status).lower()
        if s in ("accepted", "received"):
            return mission_status.STATUS_ASSIGNED
        if s in ("in_progress", "moving", "started"):
            return mission_status.STATUS_IN_PROGRESS
        if s in ("completed", "delivered", "done"):
            return mission_status.STATUS_COMPLETED
        if s in ("rejected",):
            return mission_status.STATUS_FAILED
        if s in ("failed", "error"):
            return mission_status.STATUS_FAILED
        return None

    @database_sync_to_async
    def _get_mission(self, mission_uid):
        try:
            return Mission.objects.get(mission_uid=mission_uid)
        except (Mission.DoesNotExist, ValueError, ValidationError):
            return None

    @database_sync_to_async
    def _mark_ack(self, mission_uid):
        """ثبت تأیید ربات بدون تغییر وضعیت (idempotent)."""
        try:
            Mission.objects.filter(mission_uid=mission_uid).update(
                ack_status="acknowledged", next_attempt_at=None,
            )
        except (Mission.DoesNotExist, ValueError, ValidationError):
            return

    @database_sync_to_async
    def _update_mission(self, mission_uid, new_status, robot_id, late=False):
        try:
            m = Mission.objects.get(mission_uid=mission_uid)
        except Mission.DoesNotExist:
            return
        m.status = new_status
        fields = ["status", "robot_id"]
        from django.utils import timezone as dj_timezone

        if new_status == mission_status.STATUS_IN_PROGRESS and not m.started_at:
            # زمان شروع واقعی حرکت، از گزارش ربات.
            m.started_at = dj_timezone.now()
            fields.append("started_at")
        if new_status in mission_status.FINAL_STATUSES and not m.completed_at:
            m.completed_at = dj_timezone.now()
            fields.append("completed_at")
        if new_status in (
            mission_status.STATUS_ASSIGNED,
            mission_status.STATUS_IN_PROGRESS,
            mission_status.STATUS_COMPLETED,
        ):
            # تأیید واقعی ربات (مبنای صف برای تشخیص timeout).
            m.ack_status = "acknowledged"
            m.next_attempt_at = None
            fields += ["ack_status", "next_attempt_at"]
        if new_status == mission_status.STATUS_ASSIGNED and not m.robot_id:
            m.robot_id = robot_id
        if late:
            # گزارش دیرهنگام: وضعیت قبلی مصنوعی (timeout) بود؛ حالا ربات
            # نتیجه واقعی را گزارش کرده است. خطا پاک و وضعیت واقعی اعمال میشود.
            m.ack_status = "acknowledged"
            m.error_type = ""
            m.error_message = ""
            fields += ["ack_status", "error_type", "error_message"]
            record_system_error(
                level="WARNING",
                source="websocket",
                code="late_ack",
                message=(
                    f"گزارش دیرهنگام ربات پس از Timeout: status={new_status}"
                ),
                mission_uid=str(m.mission_uid),
                robot_id=robot_id or "",
                path=f"ws/robots/{robot_id}",
            )
        m.save(update_fields=fields)
