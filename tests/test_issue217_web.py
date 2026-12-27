"""#217, #214. 웹 소스와 빌드 설정에서 지켜야 할 경계를 검사한다."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/web"


def test_dashboard_has_no_ingest_entry():
    """탭, 단추, 창과 빈 그래프의 안내에서 적재 입구를 없앤다."""
    for name in ("app/dashboard/page", "components/FileExplorer", "components/RightPanel", "components/GraphView"):
        source = (WEB / f"{name}.tsx").read_text(encoding="utf-8")
        assert "ingest" not in source.lower(), name
        assert "인제스트" not in source, name
        assert "데이터 가져오기" not in source, name


def test_web_api_has_no_external_ingest():
    """웹은 외부 서비스의 토큰을 받거나 적재 요청을 만들지 않는다."""
    api = (WEB / "lib/api.ts").read_text(encoding="utf-8")
    for marker in ("SourceType", "ingestSource", "/api/ingest", "access_token"):
        assert marker not in api


def test_query_and_visibility_still_connected():
    """질의는 오른쪽 패널에서 보내고 팩 공개 범위를 바꾸면 목록을 다시 읽는다."""
    panel = (WEB / "components/RightPanel.tsx").read_text(encoding="utf-8")
    page = (WEB / "app/dashboard/page.tsx").read_text(encoding="utf-8")
    channel = (WEB / "hooks/useDataChannel.ts").read_text(encoding="utf-8")
    assert "onClick={handleQuery}" in panel
    assert "await query(" in panel
    assert "onVisibilityChange={dataChannel.changePackVisibility}" in page
    assert "await setPackVisibility(" in channel
    assert "notifyMutationSuccess()" in channel
    assert "fetchData({ skipInFlightCheck: true })" in channel
    assert "onMutationSuccess" not in panel + page


def test_old_token_key_is_only_removed_on_mount():
    """처음 열 때 옛 키는 삭제만 시도한다. 삭제가 막혀도 초기화를 계속한다."""
    hook = (WEB / "hooks/useTokenSession.ts").read_text(encoding="utf-8")
    assert hook.count("oc_api_key") == 1
    mount, end, _ = hook.partition("useEffect(() => {")[2].partition("}, [])")
    assert end
    assert "try { localStorage.removeItem('oc_api_key') } catch" in mount
    assert "localStorage.getItem(TOKEN_KEY)" in mount
    assert "setTokenInput(initial)" in mount
    assert "setActiveToken(initial)" in mount
    assert "setHydrated(true)" in mount
    assert "persist(" not in mount
    assert "두 개 서로 다르게" not in hook


def test_token_edits_use_one_key_and_retry_after_failure():
    """사용자 토큰만 읽고 쓰고 지운다. 같은 값을 다시 입력해도 저장을 재시도한다."""
    hook = (WEB / "hooks/useTokenSession.ts").read_text(encoding="utf-8")
    assert "const TOKEN_KEY = 'oc_user_token'" in hook
    assert "if (value) localStorage.setItem(TOKEN_KEY, value)" in hook
    assert "else localStorage.removeItem(TOKEN_KEY)" in hook
    assert "setStorageNotice(null)" in hook
    assert "setActiveToken(tokenInput)" in hook
    assert "userEditedRef.current = true" in hook
    assert "if (storageNotice && userEditedRef.current) persist(tokenInput)" in hook


def test_web_build_only_runs_for_web_pull_requests():
    """웹을 바꾸지 않은 PR에는 빌드 작업 자체가 생기지 않는다."""
    workflow = ROOT / ".github/workflows/web.yml"
    assert workflow.is_file()
    config = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert config["on"] == {"pull_request": {"paths": ["apps/web/**"]}}
    steps = config["jobs"]["build"]["steps"]
    assert any(
        step.get("working-directory") == "apps/web" and step.get("run") == "npm ci && npm run build"
        for step in steps
    )
