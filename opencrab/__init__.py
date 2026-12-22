"""
OpenCrab — MetaOntology OS MCP Server Plugin.

Inspired by carcinization: all agent environments eventually evolve toward
ontology-structured forms.
"""

from opencrab.observability import db_errors as _db_errors

__version__ = "2.0.0"
__author__ = "OpenCrab Contributors"

# #892: PostgreSQL 오류 문장은 행 값을 담는다. 이 프로세스의 기록과 잡히지 않은 예외 보고에서 그 문장을 뺀다.
_db_errors.install()
