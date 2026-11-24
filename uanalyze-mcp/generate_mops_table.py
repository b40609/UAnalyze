# -*- coding: utf-8 -*-
"""動態輸出指定標的之 MOPS 官方公開財報對帳表（零寫死數字）。"""
import sys

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, "uanalyze-mcp")

from mops_audit_service import MopsAuditService


def main():
    codes = sys.argv[1:] or ["2330", "6187", "2327", "3037", "3017", "2467"]
    print(MopsAuditService.generate_audit_table_markdown(codes))


if __name__ == "__main__":
    main()
