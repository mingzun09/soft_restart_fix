#!/bin/bash
set -e

# 确保脚本在自身所在目录下运行
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

API_LEVEL="${API_LEVEL:-21}"

# 1. 检查 Rust 环境
if ! command -v cargo >/dev/null 2>&1; then
    if [ -f "$HOME/.cargo/env" ]; then
        source "$HOME/.cargo/env"
    fi
fi

if ! command -v cargo >/dev/null 2>&1; then
    echo "错误: 未找到 cargo 命令！" >&2
    echo "请先安装 Rust 工具链: curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh" >&2
    exit 1
fi

echo "使用 Cargo 版本: $(cargo --version)"

# 2. 自动检查并安装目标架构 (若使用 rustup)
TARGETS=(
    "aarch64-linux-android"
    "armv7-linux-androideabi"
    "x86_64-linux-android"
    "i686-linux-android"
)

if command -v rustup >/dev/null 2>&1; then
    INSTALLED_TARGETS="$(rustup target list --installed)"
    for t in "${TARGETS[@]}"; do
        if ! echo "$INSTALLED_TARGETS" | grep -q "^${t}\$"; then
            echo "正在添加目标架构: $t ..."
            rustup target add "$t"
        fi
    done
fi

# 3. 查找 Android NDK 路径
find_ndk() {
    # 命令行参数优先
    if [ -n "$1" ] && [ -d "$1/toolchains/llvm/prebuilt" ]; then
        echo "$1"
        return 0
    fi

    # 环境变量检测
    for env_var in "$ANDROID_NDK_HOME" "$NDK_HOME" "$ANDROID_NDK_ROOT" "$ANDROID_NDK" "$NDK_PATH"; do
        if [ -n "$env_var" ] && [ -d "$env_var/toolchains/llvm/prebuilt" ]; then
            echo "$env_var"
            return 0
        fi
    done

    # 常见 SDK / NDK 安装路径自动检测
    local candidates=(
        "$ANDROID_HOME/ndk"/*
        "$ANDROID_SDK_ROOT/ndk"/*
        "$HOME/android-sdk/ndk"/*
        "$HOME/Android/Sdk/ndk"/*
        "$HOME/Android/sdk/ndk"/*
        "/home/Android/Sdk/ndk"/*
        "/opt/android-sdk/ndk"/*
        "/opt/android-ndk"*
    )

    local valid_ndks=()
    for c in "${candidates[@]}"; do
        if [ -d "$c/toolchains/llvm/prebuilt" ]; then
            valid_ndks+=("$c")
        fi
    done

    if [ ${#valid_ndks[@]} -gt 0 ]; then
        # 按版本号排序，取最新版本
        printf "%s\n" "${valid_ndks[@]}" | sort -V | tail -n 1
        return 0
    fi

    return 1
}

NDK_PATH="$(find_ndk "$1")" || {
    echo "错误: 未找到有效的 Android NDK！" >&2
    echo "请设置 ANDROID_NDK_HOME 环境变量或作为参数传入，例如:" >&2
    echo "  export ANDROID_NDK_HOME=/path/to/ndk" >&2
    echo "  ./build.sh /path/to/ndk" >&2
    exit 1
}

echo "使用 NDK 路径: $NDK_PATH"

# 4. 自动检测 LLVM prebuilt 目录（适配当前宿主系统和架构）
PREBUILT_BASE="$NDK_PATH/toolchains/llvm/prebuilt"
HOST_OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
HOST_ARCH="$(uname -m)"
case "$HOST_ARCH" in
    x86_64|amd64) HOST_ARCH_NAME="x86_64" ;;
    aarch64|arm64) HOST_ARCH_NAME="arm64" ;;
    *) HOST_ARCH_NAME="$HOST_ARCH" ;;
esac

TOOLCHAIN=""
if [ -d "$PREBUILT_BASE/${HOST_OS}-${HOST_ARCH_NAME}/bin" ]; then
    TOOLCHAIN="$PREBUILT_BASE/${HOST_OS}-${HOST_ARCH_NAME}/bin"
elif [ -d "$PREBUILT_BASE/${HOST_OS}-x86_64/bin" ]; then
    TOOLCHAIN="$PREBUILT_BASE/${HOST_OS}-x86_64/bin"
else
    for d in "$PREBUILT_BASE"/*; do
        if [ -d "$d/bin" ]; then
            TOOLCHAIN="$d/bin"
            break
        fi
    done
fi

if [ -z "$TOOLCHAIN" ] || [ ! -d "$TOOLCHAIN" ]; then
    echo "错误: 未找到 NDK LLVM 工具链 bin 目录: $PREBUILT_BASE" >&2
    exit 1
fi

echo "使用工具链路径: $TOOLCHAIN"

mkdir -p bin

# 5. 跨架构 Cargo 编译函数
compile_rust_binary() {
    local rust_target="$1"
    local clang_wrapper="$2"
    local output_file="$3"
    local linker_env_var="$4"
    local target_dir="$PROJECT_DIR/target"

    echo "----------------------------------------"
    echo "正在编译 [$rust_target] -> $output_file ..."

    local linker_path="$TOOLCHAIN/$clang_wrapper"
    if [ ! -x "$linker_path" ]; then
        linker_path="$TOOLCHAIN/clang"
    fi

    export "$linker_env_var"="$linker_path"

    cargo build --release --locked --target "$rust_target" --target-dir "$target_dir" || return $?

    local built_bin="$target_dir/$rust_target/release/pid_wrap"
    if [ ! -f "$built_bin" ]; then
        echo "错误: 编译产物不存在: $built_bin" >&2
        return 1
    fi

    cp -f "$built_bin" "$output_file" || return $?

    if [ -x "$TOOLCHAIN/llvm-strip" ]; then
        "$TOOLCHAIN/llvm-strip" -s "$output_file" 2>/dev/null || true
    fi
    echo "完成: $output_file ($(ls -lh "$output_file" | awk '{print $5}'))"
}

compile_rust_binary "aarch64-linux-android" "aarch64-linux-android${API_LEVEL}-clang" "bin/pid_wrap_arm64" "CARGO_TARGET_AARCH64_LINUX_ANDROID_LINKER"
compile_rust_binary "armv7-linux-androideabi" "armv7a-linux-androideabi${API_LEVEL}-clang" "bin/pid_wrap_armeabi" "CARGO_TARGET_ARMV7_LINUX_ANDROIDEABI_LINKER"
compile_rust_binary "x86_64-linux-android" "x86_64-linux-android${API_LEVEL}-clang" "bin/pid_wrap_x86_64" "CARGO_TARGET_X86_64_LINUX_ANDROID_LINKER"
compile_rust_binary "i686-linux-android" "i686-linux-android${API_LEVEL}-clang" "bin/pid_wrap_x86" "CARGO_TARGET_I686_LINUX_ANDROID_LINKER"

chmod +x bin/* *.sh 2>/dev/null || true

# 6. 打包 ZIP（优先 Python3，回退至 zip + unzip）
ZIP_NAME="soft_restart_fix.zip"
ZIP_PATH="$PROJECT_DIR/$ZIP_NAME"
PACKAGE_FILES=(
    "module.prop"
    "customize.sh"
    "emulated-soft-reboot.sh"
    "bin/pid_wrap_arm64"
    "bin/pid_wrap_armeabi"
    "bin/pid_wrap_x86"
    "bin/pid_wrap_x86_64"
)
PACKAGE_TMP=""

# 只清理本次 mktemp 创建的文件，保留正式包；失败时明确旧包不是本次产物。
cleanup_package() {
    local status=$?
    case "$PACKAGE_TMP" in
        "$PROJECT_DIR"/.soft_restart_fix.*)
            rm -f -- "$PACKAGE_TMP"
            ;;
    esac
    if [ "$status" -ne 0 ]; then
        echo "错误: 打包未完成，$ZIP_PATH 未更新；请勿将已有 ZIP 作为本次构建结果。" >&2
    fi
    return "$status"
}
trap cleanup_package EXIT

echo "----------------------------------------"
echo "正在打包 $ZIP_NAME ..."

for item in "${PACKAGE_FILES[@]}"; do
    if [ ! -f "$item" ]; then
        echo "错误: 待打包必需文件不存在或不是普通文件: $item" >&2
        exit 1
    fi
done

if [ -d "$ZIP_PATH" ]; then
    echo "错误: ZIP 输出路径是目录: $ZIP_PATH" >&2
    exit 1
fi

# 临时产物与正式包位于同一文件系统，校验全部通过后再原子替换。
PACKAGE_TMP="$(mktemp "$PROJECT_DIR/.soft_restart_fix.XXXXXX")"
if command -v python3 >/dev/null 2>&1; then
    python3 - "$PACKAGE_TMP" "${PACKAGE_FILES[@]}" <<'PACKAGE_PY'
import os
import sys
import zipfile

zip_filename, *files_to_pack = sys.argv[1:]
missing = [item for item in files_to_pack if not os.path.isfile(item)]
if missing:
    raise SystemExit("必需文件缺失: " + ", ".join(missing))

with zipfile.ZipFile(zip_filename, "w", zipfile.ZIP_DEFLATED) as zf:
    for item in files_to_pack:
        zf.write(item, arcname=item)

with zipfile.ZipFile(zip_filename, "r") as zf:
    if zf.namelist() != files_to_pack:
        raise SystemExit("ZIP 条目与必需文件清单不一致")
    bad_file = zf.testzip()
    if bad_file is not None:
        raise SystemExit("ZIP 数据校验失败: " + bad_file)
PACKAGE_PY
elif command -v zip >/dev/null 2>&1; then
    if ! command -v unzip >/dev/null 2>&1; then
        echo "错误: zip 后备打包还需要 unzip，用于检查 ZIP 条目和数据完整性。" >&2
        exit 1
    fi
    # 输出至新临时文件，避免更新旧 ZIP 时保留历史条目；禁止递归打入 bin/。
    zip -q - "${PACKAGE_FILES[@]}" > "$PACKAGE_TMP"
    actual_entries="$(unzip -Z1 "$PACKAGE_TMP")"
    expected_entries="$(printf '%s\n' "${PACKAGE_FILES[@]}")"
    if [ "$actual_entries" != "$expected_entries" ]; then
        echo "错误: ZIP 条目与必需文件清单不一致。" >&2
        exit 1
    fi
    unzip -tq "$PACKAGE_TMP"
else
    echo "错误: 未找到 python3 或 zip 命令，无法打包。" >&2
    exit 1
fi

mv -f -- "$PACKAGE_TMP" "$ZIP_PATH"
PACKAGE_TMP=""
trap - EXIT
echo "Zip 包生成成功: $ZIP_PATH"
ls -lh "$ZIP_PATH"
