#!/bin/bash
# Build a single AUR or local package
# Usage: ./build-single-package.sh <package_name> <package_type>
#   package_type: "aur" or "local"

set -e
set -x

PACKAGE_NAME="$1"
PACKAGE_TYPE="$2"
OUTPUT_DIR="${OUTPUT_DIR:-./output}"
WORK_DIR="${WORK_DIR:-/tmp/skorion-build}"

if [ -z "$PACKAGE_NAME" ] || [ -z "$PACKAGE_TYPE" ]; then
    echo "Usage: $0 <package_name> <package_type>"
    echo "  package_type: aur or local"
    exit 1
fi

mkdir -p "$OUTPUT_DIR" "$WORK_DIR"

echo "==> 构建包: $PACKAGE_NAME (类型: $PACKAGE_TYPE)"

prefetch_mesa_srcdest() {
    local srcdest="$1"
    local repo_url="https://gitlab.freedesktop.org/mesa/mesa.git"
    local mirror_dir="$srcdest/mesa"
    local expected_commit="${MESA_SOURCE_COMMIT:-}"
    local attempt fetch_failures=0 origin_url

    mkdir -p "$srcdest"
    for attempt in 1 2 3 4 5; do
        if [ -d "$mirror_dir" ]; then
            origin_url=$(git -C "$mirror_dir" -c safe.bareRepository=all config --get remote.origin.url 2>/dev/null || true)
            if [ "${origin_url%.git}" != "${repo_url%.git}" ]; then
                echo "==> 清理无效的 Mesa 源码缓存目录: $mirror_dir" >&2
                rm -rf "$mirror_dir"
                fetch_failures=0
            fi
        fi

        if [ ! -d "$mirror_dir" ] || [ -z "$(ls -A "$mirror_dir" 2>/dev/null)" ]; then
            rm -rf "$mirror_dir"
            echo "==> 预拉取 Mesa 源码镜像到 $mirror_dir (尝试 $attempt/5)"
            if git -c http.version=HTTP/1.1 clone --origin=origin --mirror "$repo_url" "$mirror_dir"; then
                if [ -z "$expected_commit" ] || git -C "$mirror_dir" -c safe.bareRepository=all cat-file -e "${expected_commit}^{commit}" 2>/dev/null; then
                    return 0
                fi
                echo "⚠ 预拉取镜像缺少提交 $expected_commit" >&2
            fi
            rm -rf "$mirror_dir"
        else
            if [ -n "$expected_commit" ] && git -C "$mirror_dir" -c safe.bareRepository=all cat-file -e "${expected_commit}^{commit}" 2>/dev/null; then
                return 0
            fi
            echo "==> 更新 Mesa 源码缓存 $mirror_dir (尝试 $attempt/5)"
            if git -C "$mirror_dir" -c safe.bareRepository=all -c http.version=HTTP/1.1 fetch --all -p; then
                if [ -z "$expected_commit" ] || git -C "$mirror_dir" -c safe.bareRepository=all cat-file -e "${expected_commit}^{commit}" 2>/dev/null; then
                    return 0
                fi
                echo "⚠ 更新后镜像仍缺少提交 $expected_commit" >&2
            fi
            fetch_failures=$((fetch_failures + 1))
            if [ "$fetch_failures" -ge 3 ]; then
                echo "==> 增量更新连续失败，重建 Mesa 源码镜像: $mirror_dir" >&2
                rm -rf "$mirror_dir"
                fetch_failures=0
            fi
        fi

        if [ "$attempt" -lt 5 ]; then
            sleep $((attempt * 5))
        fi
    done

    echo "==> 错误: 无法预拉取 Mesa 源码到 $mirror_dir" >&2
    return 1
}

# =============================================================================
# 构建 AUR 包
# =============================================================================
if [ "$PACKAGE_TYPE" = "aur" ]; then
    cd "$WORK_DIR"
    
    # 克隆 AUR 仓库
    if [ ! -d "$PACKAGE_NAME" ]; then
        echo "==> 克隆 AUR 包: $PACKAGE_NAME"
        git clone "https://aur.archlinux.org/${PACKAGE_NAME}.git"
    fi
    
    cd "$PACKAGE_NAME"
    git pull || true
    
    # Apply PKGBUILD patches if defined
    if [ -f "$GITHUB_WORKSPACE/pkgbuild-patches.conf" ]; then
        while IFS= read -r line || [ -n "$line" ]; do
            [[ "$line" =~ ^# ]] && continue
            [[ -z "$line" ]] && continue
            pkg_field="${line%%|||*}"
            rest="${line#*|||}"
            search="${rest%%|||*}"
            replace="${rest#*|||}"
            if [ "$pkg_field" = "$PACKAGE_NAME" ] && [ -n "$search" ]; then
                echo "==> Patching PKGBUILD: '${search}' -> '${replace}'"
                sed -i "s|${search}|${replace}|g" PKGBUILD
            fi
        done < "$GITHUB_WORKSPACE/pkgbuild-patches.conf"
    fi

    # 检查是否需要 pin 到特定版本
    if [ -f "$GITHUB_WORKSPACE/aur-pinned.conf" ]; then
        PIN_COMMIT=$(grep "^${PACKAGE_NAME}=" "$GITHUB_WORKSPACE/aur-pinned.conf" | cut -d'=' -f2 || true)
        if [ -n "$PIN_COMMIT" ]; then
            echo "==> Pin 到版本: $PIN_COMMIT"
            git checkout "$PIN_COMMIT"
        fi
    fi

    # Let makepkg derive Mesa's LLVM soname dependency from the linked binaries.
    # A hardcoded ABI becomes uninstallable after an Arch LLVM upgrade. Keeping
    # the bare .so dependency retains the correct ABI pin in the built package.
    # Apply after checkout so pinned recipes receive the same normalization.
    case "$PACKAGE_NAME" in
        mesa-git|lib32-mesa-git)
            if [ -n "${MESA_SOURCE_COMMIT:-}" ]; then
                [[ "$MESA_SOURCE_COMMIT" =~ ^[0-9a-f]{40}$ ]] || exit 1
                mesa_source='mesa::git+https://gitlab.freedesktop.org/mesa/mesa.git#branch=main'
                occurrences=$(grep -Fo -- "$mesa_source" PKGBUILD | wc -l)
                if [ "$occurrences" -ne 1 ]; then
                    echo "Unexpected Mesa VCS source entry; refusing an unpinned build" >&2
                    exit 1
                fi
                sed -i "s|\(mesa::git+https://gitlab[.]freedesktop[.]org/mesa/mesa[.]git\)#branch=main\(['\"]\)|\1#commit=$MESA_SOURCE_COMMIT\2|" PKGBUILD
                grep -Fq -- "mesa::git+https://gitlab.freedesktop.org/mesa/mesa.git#commit=$MESA_SOURCE_COMMIT" PKGBUILD
                if [ "$(grep -cFx 'pkgver() {' PKGBUILD)" -ne 1 ]; then
                    echo "Unexpected Mesa pkgver function; cannot verify the pinned checkout" >&2
                    exit 1
                fi
                # makepkg enters srcdir for pkgver. Check the actual full SHA
                # before building, rather than only its filename abbreviation.
                sed -i '/^pkgver() {$/a\    [[ $(git -C mesa rev-parse HEAD) == '"$MESA_SOURCE_COMMIT"' ]] || return 1' PKGBUILD
            fi
            sed -E -i "s/(['\"])libLLVM[.]so=[0-9][0-9.]*-(32|64)\\1/\\1libLLVM.so\\1/g" PKGBUILD
            if [ -n "${SRCDEST:-}" ] && grep -Fq -- 'mesa::git+https://gitlab.freedesktop.org/mesa/mesa.git' PKGBUILD; then
                prefetch_mesa_srcdest "$SRCDEST"
            fi
            ;;
    esac

    # 使用 pikaur 构建（自动处理依赖）
    echo "==> 使用 pikaur 构建 $PACKAGE_NAME"
    if [ -n "${SRCDEST:-}" ]; then
        echo "==> 源码将缓存到: $SRCDEST"
        PKGDEST="$OUTPUT_DIR" SRCDEST="$SRCDEST" MAKEFLAGS="-j$(nproc)" \
            pikaur --noconfirm -S -P PKGBUILD
    else
        PKGDEST="$OUTPUT_DIR" MAKEFLAGS="-j$(nproc)" \
            pikaur --noconfirm -S -P PKGBUILD
    fi
    
# =============================================================================
# 构建本地包
# =============================================================================
elif [ "$PACKAGE_TYPE" = "local" ]; then
    PACKAGE_DIR="$GITHUB_WORKSPACE/local/$PACKAGE_NAME"
    
    if [ ! -d "$PACKAGE_DIR" ]; then
        echo "==> 错误: 本地包目录不存在: $PACKAGE_DIR"
        exit 1
    fi
    
    cd "$PACKAGE_DIR"

    # Recheck the stable family against this builder's synchronized provider,
    # not the metadata seen by the earlier detection job. LLVM is installed by
    # pikaur later, so the installed-package database is not usable here.
    if [ "$PACKAGE_NAME" = "lib32-mesa" ]; then
        RECIPE_VERSION=$(
            unset epoch pkgver pkgrel
            source PKGBUILD || exit 1
            printf '%s%s-%s\n' "${epoch:+${epoch}:}" "$pkgver" "$pkgrel"
        )
        python3 "$GITHUB_WORKSPACE/scripts/check-lib32-mesa-llvm.py" \
            --recipe-version "$RECIPE_VERSION" \
            --provider-db /var/lib/pacman/sync/multilib.db
    fi
    
    # 本地包也使用 pikaur（自动处理依赖，包括 AUR）
    echo "==> 使用 pikaur 构建本地包: $PACKAGE_NAME"
    if [ -n "${SRCDEST:-}" ]; then
        echo "==> 源码将缓存到: $SRCDEST"
        PKGDEST="$OUTPUT_DIR" SRCDEST="$SRCDEST" MAKEFLAGS="-j$(nproc)" \
            pikaur --noconfirm -S -P PKGBUILD
    else
        PKGDEST="$OUTPUT_DIR" MAKEFLAGS="-j$(nproc)" \
            pikaur --noconfirm -S -P PKGBUILD
    fi
else
    echo "==> 错误: 未知的包类型: $PACKAGE_TYPE"
    exit 1
fi

# =============================================================================
# 后处理
# =============================================================================
cd "$OUTPUT_DIR"

# 删除 debug 包
rm -f *-debug-*.pkg.tar.zst
echo "==> 已删除 debug 包"

# 移除 epoch (:) 从文件名（artifact 不支持）
for file in *:*.pkg.tar.zst; do
    [ -f "$file" ] || continue
    new_name="${file//:/--}"
    mv "$file" "$new_name"
    echo "==> 移除 epoch: $file -> $new_name"
done

echo "==> 构建完成: $PACKAGE_NAME"
ls -lh *.pkg.tar.zst 2>/dev/null || echo "警告: 未找到构建的包"
