# -*- coding: utf-8 -*-
"""入库总览（M6）只读接口。"""
from backend.domain import inbound_overview

from api.runtime import ApiError


class InboundMixin:
    def api_inbound_overview(self, _match, query):
        self.require("page.inbound")
        raw_days = (query.get("days") or [""])[0].strip()
        raw_date = (query.get("date") or [""])[0].strip()
        try:
            days = int(raw_days) if raw_days else inbound_overview.DEFAULT_DAYS
        except ValueError:
            raise ApiError(400, "days 必须是整数")
        try:
            payload = inbound_overview.overview(
                self.conn, self.user, days=days, anchor_date=raw_date or None
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        self.json_out(payload)

    def api_inbound_pending_rows(self, _match, query):
        self.require("page.inbound")
        raw_date = (query.get("date") or [""])[0].strip()
        raw_recv_date = (query.get("recv_date") or [""])[0].strip()
        raw_zone = (query.get("zone") or [""])[0].strip()
        raw_limit = (query.get("limit") or ["50"])[0].strip()
        raw_offset = (query.get("offset") or ["0"])[0].strip()
        try:
            limit = int(raw_limit) if raw_limit else 50
            offset = int(raw_offset) if raw_offset else 0
        except ValueError:
            raise ApiError(400, "limit/offset 必须是整数")
        try:
            payload = inbound_overview.pending_rows(
                self.conn, self.user, zone=raw_zone or None,
                recv_date=raw_recv_date or None, limit=limit, offset=offset,
                anchor_date=raw_date or None,
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        self.json_out(payload)
