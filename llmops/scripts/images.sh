# shellcheck shell=sh
# Shared image selection helpers. Source after setting ROOT.

sai_load_images() {
    _sai_env_file=${1:-${LLMOPS_ENV_FILE:-"$ROOT/deploy/compose/.env"}}
    if [ -n "${2:-}" ]; then
        _sai_out=$(python3 "$ROOT/llmops/scripts/images.py" \
            --env-file "$_sai_env_file" --output "$2") || exit 2
    else
        _sai_out=$(python3 "$ROOT/llmops/scripts/images.py" \
            --env-file "$_sai_env_file") || exit 2
    fi
    eval "$_sai_out"
    export SOVEREIGNAI_IMAGE_MODE \
        LITELLM_IMAGE OLLAMA_IMAGE VLLM_IMAGE REDIS_IMAGE \
        LANGFUSE_IMAGE LANGFUSE_WORKER_IMAGE CLICKHOUSE_IMAGE \
        MOONSHOT_BUILD_IMAGE MOONSHOT_RUNTIME_IMAGE \
        POSTGRES_IMAGE MINIO_IMAGE HAPROXY_IMAGE \
        LITELLM_PYTHON LITELLM_BIN LITELLM_USER \
        OLLAMA_BIN OLLAMA_HOME OLLAMA_USER \
        VLLM_PYTHON VLLM_HOME VLLM_CACHE_DIR VLLM_USER \
        REDIS_USER CLICKHOUSE_USER
}

sai_default_notice() {
    [ "$SOVEREIGNAI_IMAGE_MODE" = official ] || return 0
    printf '%s\n' 'Official public images are in use (no registry login required). Docker Hardened Images (DHI) are strongly recommended: run docker login dhi.io, then set SOVEREIGNAI_IMAGES=dhi. 提示：当前使用官方公开镜像（免登录）。强烈建议改用 Docker Hardened Images (DHI)：先执行 docker login dhi.io，再设置 SOVEREIGNAI_IMAGES=dhi。' >&2
}

sai_require_dhi() {
    [ "$SOVEREIGNAI_IMAGE_MODE" = dhi ] || return 0
    _sai_missing=
    for _sai_ref in "$@"; do
        case "$_sai_ref" in
            dhi.io/*) ;;
            *) continue ;;
        esac
        if docker image inspect "$_sai_ref" >/dev/null 2>&1; then
            continue
        fi
        if docker manifest inspect "$_sai_ref" >/dev/null 2>&1 ||
            docker manifest inspect "${_sai_ref%@*}" >/dev/null 2>&1; then
            return 0
        fi
        _sai_missing=$_sai_ref
        break
    done
    [ -n "$_sai_missing" ] || return 0
    {
        echo "DHI images require authentication before they can be pulled."
        echo "Required image is not available locally: $_sai_missing"
        echo "Run: docker login dhi.io"
        echo "Then retry, or use the default public images with SOVEREIGNAI_IMAGES=official."
    } >&2
    return 1
}
