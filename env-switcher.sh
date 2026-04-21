#!/bin/bash
# ============================================================================
# 环境切换工具 - Shell包装脚本
# ============================================================================
# 此脚本让用户无需手动写 eval，直接运行即可自动注入环境变量
#
# 使用方法:
#   1. 在 ~/.bashrc 或 ~/.zshrc 中添加:
#      source /path/to/env-switcher.sh
#   
#   2. 然后直接运行:
#      env-switcher apply web-dev
#      env-switcher rollback
#      env-switcher list
#
# 原理:
#   - 对于 apply/rollback 命令，自动调用 Python 并 eval 输出的命令
#   - 对于其他命令，直接调用 Python
# ============================================================================

# 获取脚本所在目录
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_SCRIPT="$SCRIPT_DIR/env_switcher.py"

env-switcher() {
    local cmd="$1"
    
    # 根据命令决定是否需要eval
    if [[ "$cmd" == "apply" || "$cmd" == "rollback" ]]; then
        # 需要注入环境变量的命令：自动eval
        # 收集所有参数并传给Python
        local eval_output
        eval_output="$(python3 "$PYTHON_SCRIPT" "$@" --eval 2>&1)"
        local exit_code=$?
        
        # 分离输出：找到以 export 或 unset 开头的行进行eval
        # 其他行正常显示
        local env_commands=""
        local other_output=""
        
        while IFS= read -r line; do
            if [[ "$line" == export* || "$line" == unset* ]]; then
                env_commands+="$line"$'\n'
            else
                other_output+="$line"$'\n'
            fi
        done <<< "$eval_output"
        
        # 显示非命令输出
        if [[ -n "$other_output" ]]; then
            echo -e "$other_output"
        fi
        
        # 执行环境变量命令（eval）
        if [[ -n "$env_commands" ]]; then
            eval "$env_commands"
        fi
        
        return $exit_code
    else
        # 其他命令：直接调用Python
        python3 "$PYTHON_SCRIPT" "$@"
    fi
}

# 提供一个安装函数，帮助用户设置别名
env-switcher-install() {
    local shell_rc
    local shell_name="$(basename "$SHELL")"
    
    case "$shell_name" in
        bash)
            shell_rc="$HOME/.bashrc"
            ;;
        zsh)
            shell_rc="$HOME/.zshrc"
            ;;
        fish)
            echo "Fish shell 请手动添加到 ~/.config/fish/config.fish"
            return 1
            ;;
        *)
            echo "未知的shell类型，请手动添加到配置文件"
            return 1
            ;;
    esac
    
    # 检查是否已添加
    local source_line="source \"$SCRIPT_DIR/env-switcher.sh\""
    
    if grep -qF "$source_line" "$shell_rc" 2>/dev/null; then
        echo "✓ 已安装到 $shell_rc"
        return 0
    fi
    
    # 添加到配置文件
    echo "" >> "$shell_rc"
    echo "# 环境切换工具" >> "$shell_rc"
    echo "$source_line" >> "$shell_rc"
    
    echo "✓ 已添加到 $shell_rc"
    echo ""
    echo "请运行以下命令使其立即生效："
    echo "  source $shell_rc"
    echo ""
    echo "然后就可以直接使用："
    echo "  env-switcher apply web-dev"
    echo "  env-switcher rollback"
    echo "  env-switcher list"
}

# 提示信息（仅在首次source时显示）
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    echo "环境切换工具 Shell包装脚本"
    echo ""
    echo "请按以下步骤安装："
    echo ""
    echo "方式1: 临时使用（当前shell会话有效）"
    echo "  source $0"
    echo ""
    echo "方式2: 永久安装"
    echo "  env-switcher-install"
    echo ""
    echo "安装后使用方法："
    echo "  env-switcher apply web-dev    # 应用配置，自动注入环境变量"
    echo "  env-switcher rollback         # 回切，自动unset环境变量"
    echo "  env-switcher list             # 列出配置"
    echo "  env-switcher status           # 查看状态"
    echo "  env-switcher clean            # 清理所有配置"
fi
