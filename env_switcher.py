#!/usr/bin/env python3
"""
环境切换工具 v2 - 改进版
支持:
- 环境变量自动注入 (通过eval模式)
- 多平台端口转发 (macOS pfctl + Linux iptables/nftables)
- 增量hosts管理 (不影响用户手动配置)
- 事务性切换 (失败自动回滚)
- 完整冲突检测 (检查系统现有配置)
- 增量备份与回切
"""

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union


# ============================================================================
# 配置与常量
# ============================================================================

CONFIG_DIR = Path.home() / ".config" / "env-switcher"
PROFILES_DIR = CONFIG_DIR / "profiles"
BACKUPS_DIR = CONFIG_DIR / "backups"
STATE_FILE = CONFIG_DIR / "state.json"
HOSTS_FILE = Path("/etc/hosts")

# 标记常量
HOSTS_MARKER_PREFIX = "# env-switcher:"
ENV_MARKER = "# === ENV-SWITCHER ==="


# ============================================================================
# 工具函数
# ============================================================================

def init_config_dir():
    """初始化配置目录"""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists():
        with open(STATE_FILE, "w") as f:
            json.dump({
                "current_profile": None,
                "active_entries": {"hosts": [], "env_vars": [], "port_forwards": []},
                "backup_history": []
            }, f, indent=2)


def get_state() -> Dict:
    """获取当前状态"""
    with open(STATE_FILE, "r") as f:
        return json.load(f)


def save_state(state: Dict):
    """保存状态"""
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def detect_os() -> str:
    """检测操作系统"""
    system = platform.system().lower()
    if system == "darwin":
        return "macos"
    elif system == "linux":
        return "linux"
    return system


def run_command(cmd: List[str], sudo: bool = False, check: bool = True) -> Tuple[int, str, str]:
    """运行命令"""
    if sudo and os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False
        )
        if check and result.returncode != 0:
            raise RuntimeError(f"命令失败: {' '.join(cmd)}\nstdout: {result.stdout}\nstderr: {result.stderr}")
        return result.returncode, result.stdout, result.stderr
    except FileNotFoundError:
        return -1, "", f"命令未找到: {cmd[0]}"


# ============================================================================
# 数据模型
# ============================================================================

@dataclass
class HostsEntry:
    """Hosts条目"""
    ip: str
    hostnames: List[str]
    profile: Optional[str] = None
    entry_id: Optional[str] = None
    
    def to_line(self, include_marker: bool = True) -> str:
        """转换为hosts文件行"""
        line = f"{self.ip}\t{' '.join(self.hostnames)}"
        if include_marker and self.profile:
            marker = f"{HOSTS_MARKER_PREFIX} profile={self.profile}"
            if self.entry_id:
                marker += f", id={self.entry_id}"
            line = f"{line}\t{marker}"
        return line + "\n"
    
    @classmethod
    def from_line(cls, line: str) -> Optional['HostsEntry']:
        """从hosts文件行解析"""
        line = line.strip()
        if not line or line.startswith("#"):
            # 检查是否是带标记的注释行
            if HOSTS_MARKER_PREFIX in line:
                # 这是一个标记行，但没有实际内容
                return None
            return None
        
        # 分离标记
        marker_match = re.search(r'\s+' + re.escape(HOSTS_MARKER_PREFIX) + r'\s*(.+)', line)
        marker_info = {}
        if marker_match:
            marker_content = marker_match.group(1)
            line = line[:marker_match.start()].strip()
            for part in marker_content.split(','):
                part = part.strip()
                if '=' in part:
                    key, value = part.split('=', 1)
                    marker_info[key.strip()] = value.strip()
        
        # 解析实际的hosts条目
        parts = line.split()
        if len(parts) < 2:
            return None
        
        return cls(
            ip=parts[0],
            hostnames=parts[1:],
            profile=marker_info.get('profile'),
            entry_id=marker_info.get('id')
        )


@dataclass
class EnvVar:
    """环境变量"""
    key: str
    value: str
    profile: Optional[str] = None


@dataclass
class PortForward:
    """端口转发规则"""
    protocol: str  # tcp, udp
    from_port: int
    to_ip: str
    to_port: int
    profile: Optional[str] = None


@dataclass
class Profile:
    """配置档案"""
    name: str
    description: str = ""
    hosts: List[HostsEntry] = field(default_factory=list)
    env_vars: List[EnvVar] = field(default_factory=list)
    port_forwards: List[PortForward] = field(default_factory=list)
    
    @classmethod
    def load(cls, name: str) -> 'Profile':
        """从文件加载配置档案"""
        file_path = PROFILES_DIR / f"{name}.json"
        if not file_path.exists():
            raise ValueError(f"配置档案不存在: {name}")
        
        with open(file_path, "r") as f:
            data = json.load(f)
        
        return cls(
            name=data["name"],
            description=data.get("description", ""),
            hosts=[HostsEntry(**h) for h in data.get("hosts", [])],
            env_vars=[EnvVar(**e) for e in data.get("env_vars", [])],
            port_forwards=[PortForward(**p) for p in data.get("port_forwards", [])]
        )
    
    def save(self):
        """保存到文件"""
        file_path = PROFILES_DIR / f"{self.name}.json"
        data = {
            "name": self.name,
            "description": self.description,
            "hosts": [h.__dict__ for h in self.hosts],
            "env_vars": [e.__dict__ for e in self.env_vars],
            "port_forwards": [p.__dict__ for p in self.port_forwards]
        }
        with open(file_path, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)


# ============================================================================
# 事务管理
# ============================================================================

class TransactionState(Enum):
    """事务状态"""
    INITIAL = auto()
    VALIDATING = auto()
    APPLYING = auto()
    COMMITTED = auto()
    ROLLING_BACK = auto()
    ROLLED_BACK = auto()
    FAILED = auto()


@dataclass
class RollbackAction:
    """回滚操作"""
    description: str
    action: Callable[[], None]
    order: int = 0  # 回滚顺序，数字大的先回滚


class Transaction:
    """事务管理器
    
    实现两阶段提交:
    1. 验证阶段: 检查所有配置，记录回滚操作
    2. 应用阶段: 依次应用配置，失败则执行已记录的回滚操作
    """
    
    def __init__(self, name: str = "unnamed"):
        self.name = name
        self.state = TransactionState.INITIAL
        self._rollback_actions: List[RollbackAction] = []
        self._applied_actions: int = 0
        self.error: Optional[Exception] = None
    
    def add_rollback(self, description: str, action: Callable[[], None], order: int = 0):
        """添加回滚操作
        
        Args:
            description: 操作描述
            action: 回滚函数
            order: 回滚顺序，数字大的先回滚（后进先出）
        """
        self._rollback_actions.append(RollbackAction(
            description=description,
            action=action,
            order=order
        ))
    
    @contextmanager
    def step(self, description: str, rollback: Optional[Callable[[], None]] = None):
        """执行一个事务步骤
        
        Args:
            description: 步骤描述
            rollback: 回滚函数（如果此步骤之后失败，需要执行的操作）
        """
        order = len(self._rollback_actions)
        print(f"  [步骤] {description}")
        try:
            yield
            self._applied_actions += 1
            if rollback:
                self.add_rollback(f"撤销: {description}", rollback, order)
        except Exception as e:
            self.error = e
            print(f"  [失败] {description}: {e}")
            self._rollback()
            raise
    
    def _rollback(self):
        """执行回滚"""
        if self.state == TransactionState.ROLLING_BACK:
            return
        
        self.state = TransactionState.ROLLING_BACK
        print(f"\n[事务回滚] {self.name}")
        
        # 按逆序回滚（后进先出）
        sorted_actions = sorted(self._rollback_actions, key=lambda a: -a.order)
        
        for action in sorted_actions:
            try:
                print(f"  [回滚] {action.description}")
                action.action()
            except Exception as e:
                print(f"  [回滚警告] {action.description} 失败: {e}")
        
        self.state = TransactionState.ROLLED_BACK
        print("[回滚完成]")


# ============================================================================
# 管理器基类与接口
# ============================================================================

class ConfigManager(ABC):
    """配置管理器基类"""
    
    @abstractmethod
    def get_current(self) -> Any:
        """获取当前配置"""
        pass
    
    @abstractmethod
    def validate(self, config: Any, transaction: Transaction) -> None:
        """验证配置
        
        在验证阶段调用，检查是否可以应用
        """
        pass
    
    @abstractmethod
    def apply(self, config: Any, transaction: Transaction) -> None:
        """应用配置
        
        在应用阶段调用，实际修改系统配置
        """
        pass
    
    @abstractmethod
    def get_conflicts(self, config: Any) -> List[str]:
        """检查配置冲突
        
        检查与系统现有配置的冲突
        """
        pass


# ============================================================================
# Hosts管理器（增量式）
# ============================================================================

class HostsManager(ConfigManager):
    """Hosts文件管理器 - 增量式管理
    
    只管理带标记的条目，不影响用户手动配置
    标记格式: # env-switcher: profile=xxx, id=xxx
    """
    
    def __init__(self):
        self.marker_prefix = HOSTS_MARKER_PREFIX
    
    def _read_hosts(self) -> List[str]:
        """读取hosts文件所有行"""
        try:
            with open(HOSTS_FILE, "r") as f:
                return f.readlines()
        except PermissionError:
            raise PermissionError(
                f"权限不足，无法读取hosts文件 ({HOSTS_FILE})。\n"
                f"  建议使用 sudo 运行此命令。\n"
                f"  命令示例: sudo python3 env_switcher.py apply web-dev"
            )
        except FileNotFoundError:
            raise FileNotFoundError(f"hosts文件不存在: {HOSTS_FILE}")
    
    def _write_hosts(self, lines: List[str]):
        """写入hosts文件（需要sudo）"""
        content = "".join(lines)
        temp_file = Path("/tmp/env_switcher_hosts.tmp")
        
        try:
            with open(temp_file, "w") as f:
                f.write(content)
        except Exception as e:
            raise RuntimeError(f"无法写入临时文件: {e}")
        
        try:
            if os.geteuid() != 0:
                ret, _, stderr = run_command(
                    ["cp", str(temp_file), str(HOSTS_FILE)],
                    sudo=True, check=False
                )
                if ret != 0:
                    if "Permission denied" in stderr:
                        raise PermissionError(
                            f"权限不足，无法写入hosts文件 ({HOSTS_FILE})。\n"
                            f"  建议使用 sudo 运行此命令。\n"
                            f"  命令示例: sudo python3 env_switcher.py apply web-dev"
                        )
                    else:
                        raise RuntimeError(f"写入hosts文件失败: {stderr}")
            else:
                shutil.copy2(temp_file, HOSTS_FILE)
        finally:
            if temp_file.exists():
                temp_file.unlink()
    
    def get_current(self, raise_on_permission_error: bool = True) -> Dict[str, List[HostsEntry]]:
        """获取当前所有hosts条目
        
        Args:
            raise_on_permission_error: 如果为True，权限不足时抛出异常
                                        如果为False，权限不足时返回空数据并给出警告
        
        Returns:
            {
                "managed": [...],  # 由env-switcher管理的条目
                "user": [...],      # 用户手动配置的条目
            }
        """
        try:
            lines = self._read_hosts()
            managed = []
            user = []
            
            for line in lines:
                entry = HostsEntry.from_line(line)
                if entry:
                    if entry.profile:
                        managed.append(entry)
                    else:
                        user.append(entry)
            
            return {"managed": managed, "user": user}
        except PermissionError as e:
            if raise_on_permission_error:
                raise
            else:
                print("  ⚠ 权限不足，无法读取hosts文件")
                print("    冲突检测可能不准确。建议使用 sudo 运行此命令。")
                return {"managed": [], "user": []}
    
    def get_managed_by_profile(self, profile_name: str) -> List[HostsEntry]:
        """获取指定profile管理的条目"""
        current = self.get_current()
        return [e for e in current["managed"] if e.profile == profile_name]
    
    def validate(self, entries: List[HostsEntry], transaction: Transaction) -> None:
        """验证hosts配置"""
        # 检查是否有权限
        if os.geteuid() != 0:
            # 尝试检查是否可以sudo
            try:
                run_command(["echo", "test"], sudo=True, check=True)
            except RuntimeError:
                raise PermissionError("需要sudo权限修改hosts文件")
    
    def apply(self, entries: List[HostsEntry], transaction: Transaction) -> None:
        """应用hosts配置"""
        if not entries:
            return
        
        # 先备份当前由该profile管理的条目（用于回滚）
        profile_name = entries[0].profile if entries else None
        existing_entries = self.get_managed_by_profile(profile_name) if profile_name else []
        
        # 执行实际修改
        lines = self._read_hosts()
        
        # 1. 移除该profile旧的条目
        new_lines = []
        for line in lines:
            if self.marker_prefix in line:
                # 检查是否是当前profile的条目
                if profile_name and f"profile={profile_name}" in line:
                    continue  # 跳过，将被替换
            new_lines.append(line)
        
        # 2. 添加新条目（确保文件末尾有换行）
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines.append("\n")
        
        for entry in entries:
            entry.profile = profile_name
            new_lines.append(entry.to_line())
        
        # 注册回滚操作
        def rollback():
            # 恢复到之前的状态
            current_lines = self._read_hosts()
            restored_lines = []
            
            # 移除刚添加的条目
            for line in current_lines:
                if self.marker_prefix in line:
                    if profile_name and f"profile={profile_name}" in line:
                        continue
                restored_lines.append(line)
            
            # 恢复旧条目
            if existing_entries:
                if restored_lines and not restored_lines[-1].endswith("\n"):
                    restored_lines.append("\n")
                for entry in existing_entries:
                    restored_lines.append(entry.to_line())
            
            self._write_hosts(restored_lines)
        
        transaction.add_rollback(f"恢复hosts条目 ({len(entries)}条)", rollback)
        
        # 写入文件
        self._write_hosts(new_lines)
    
    def get_conflicts(self, entries: List[HostsEntry]) -> List[str]:
        """检查hosts冲突
        
        检查:
        1. 相同hostname映射到不同IP（包括用户手动配置的）
        2. 系统中已存在的冲突
        
        注意: 权限不足时会给出警告，但不会抛出异常
        """
        conflicts = []
        
        # 处理空列表情况
        if not entries:
            return conflicts
        
        # 使用 raise_on_permission_error=False，这样权限不足时会给出警告但不会崩溃
        # 冲突检测可能不准确，但至少不会让整个应用崩溃
        current = self.get_current(raise_on_permission_error=False)
        
        # 构建hostname到IP的映射
        all_hostname_map: Dict[str, Set[str]] = {}
        
        # 添加用户配置（确保是列表）
        user_entries = current.get("user", []) or []
        for entry in user_entries:
            if not entry or not hasattr(entry, 'hostnames') or not entry.hostnames:
                continue
            for hostname in entry.hostnames:
                if not hostname:
                    continue
                if hostname not in all_hostname_map:
                    all_hostname_map[hostname] = set()
                if entry.ip:
                    all_hostname_map[hostname].add(entry.ip)
        
        # 添加其他profile的配置
        managed_entries = current.get("managed", []) or []
        target_profile = entries[0].profile if entries and entries[0].profile else None
        
        for entry in managed_entries:
            if not entry:
                continue
            # 排除将要被替换的同profile条目
            if target_profile and entry.profile == target_profile:
                continue
            if not hasattr(entry, 'hostnames') or not entry.hostnames:
                continue
            for hostname in entry.hostnames:
                if not hostname:
                    continue
                if hostname not in all_hostname_map:
                    all_hostname_map[hostname] = set()
                if entry.ip:
                    all_hostname_map[hostname].add(entry.ip)
        
        # 检查新条目
        for entry in entries:
            if not entry or not entry.ip or not entry.hostnames:
                continue
            new_ip = entry.ip
            for hostname in entry.hostnames:
                if not hostname:
                    continue
                if hostname in all_hostname_map:
                    existing_ips = all_hostname_map[hostname]
                    if new_ip not in existing_ips:
                        conflicts.append(
                            f"Hosts冲突: 主机名 '{hostname}' 已映射到 {existing_ips}，新配置尝试映射到 {new_ip}"
                        )
        
        return conflicts
    
    def remove_profile_entries(self, profile_name: str) -> List[HostsEntry]:
        """移除指定profile的所有条目
        
        Returns:
            被移除的条目列表（可用于恢复）
        """
        entries = self.get_managed_by_profile(profile_name)
        if not entries:
            return []
        
        lines = self._read_hosts()
        new_lines = []
        
        for line in lines:
            if self.marker_prefix in line and f"profile={profile_name}" in line:
                continue
            new_lines.append(line)
        
        self._write_hosts(new_lines)
        return entries
    
    def restore_entries(self, entries: List[HostsEntry]):
        """恢复条目"""
        if not entries:
            return
        
        lines = self._read_hosts()
        
        # 确保文件末尾有换行
        if lines and not lines[-1].endswith("\n"):
            lines.append("\n")
        
        for entry in entries:
            lines.append(entry.to_line())
        
        self._write_hosts(lines)


# ============================================================================
# 环境变量管理器
# ============================================================================

SCRIPT_FILE = CONFIG_DIR / "env.sh"

class EnvVarManager(ConfigManager):
    """环境变量管理器
    
    支持两种模式：
    1. eval模式: 输出export命令到stdout，供shell eval执行
    2. 脚本模式: 生成source脚本，用户只需运行一次
    """
    
    def __init__(self):
        self._tracked_vars: Dict[str, str] = {}  # 追踪本次会话设置的变量
        self._original_values: Dict[str, Optional[str]] = {}  # 原始值（用于unset）
    
    def get_current(self) -> Dict[str, str]:
        """获取当前shell环境变量"""
        return dict(os.environ)
    
    def validate(self, env_vars: List[EnvVar], transaction: Transaction) -> None:
        """验证环境变量配置"""
        # 环境变量不需要特殊权限验证
        pass
    
    def apply(self, env_vars: List[EnvVar], transaction: Transaction) -> None:
        """记录环境变量（不实际设置，而是生成export命令）
        
        实际的设置由shell通过eval完成
        """
        for var in env_vars:
            # 记录原始值（用于生成unset命令）
            if var.key not in self._original_values:
                self._original_values[var.key] = os.environ.get(var.key)
            self._tracked_vars[var.key] = var.value
    
    def get_conflicts(self, env_vars: List[EnvVar]) -> List[str]:
        """检查环境变量冲突
        
        检查当前shell中已存在的不同值
        """
        conflicts = []
        
        # 处理空列表情况
        if not env_vars:
            return conflicts
        
        current = self.get_current()
        
        for var in env_vars:
            if not var or not var.key:
                continue
            if var.key in current:
                existing_value = current[var.key]
                if existing_value != var.value:
                    conflicts.append(
                        f"环境变量冲突: {var.key} 当前值为 '{existing_value}'，新值为 '{var.value}'"
                    )
        
        return conflicts
    
    def generate_export_commands(self, env_vars: List[EnvVar]) -> str:
        """生成export命令"""
        commands = []
        for var in env_vars:
            # 转义value中的特殊字符
            escaped_value = var.value.replace("'", "'\"'\"'")
            commands.append(f"export {var.key}='{escaped_value}'")
        return "; ".join(commands) + ";" if commands else ""
    
    def generate_unset_commands(self, keys: List[str]) -> str:
        """生成unset命令"""
        commands = []
        for key in keys:
            original = self._original_values.get(key)
            if original is None:
                commands.append(f"unset {key}")
            else:
                # 恢复原始值
                escaped_value = original.replace("'", "'\"'\"'")
                commands.append(f"export {key}='{escaped_value}'")
        return "; ".join(commands) + ";" if commands else ""
    
    def generate_source_script(self, env_vars: List[EnvVar], keys_to_unset: Optional[List[str]] = None) -> Path:
        """生成source脚本文件
        
        用户只需运行: source ~/.config/env-switcher/env.sh
        
        Args:
            env_vars: 要设置的环境变量
            keys_to_unset: 要unset的环境变量（从旧配置中）
            
        Returns:
            脚本文件路径
        """
        # 确保配置目录存在
        init_config_dir()
        
        lines = [
            "#!/bin/bash",
            "# 环境变量配置脚本",
            f"# 生成时间: {datetime.now().isoformat()}",
            "",
            "# 清空/恢复之前的变量",
        ]
        
        # 处理unset
        if keys_to_unset:
            for key in keys_to_unset:
                original = self._original_values.get(key)
                if original is None:
                    lines.append(f"unset {key}")
                else:
                    escaped_value = original.replace("'", "'\"'\"'")
                    lines.append(f"export {key}='{escaped_value}'")
        else:
            lines.append("# 没有需要unset的变量")
        
        lines.extend([
            "",
            "# 设置新的环境变量",
        ])
        
        # 处理set
        if env_vars:
            for var in env_vars:
                escaped_value = var.value.replace("'", "'\"'\"'")
                lines.append(f"export {var.key}='{escaped_value}'")
        else:
            lines.append("# 没有需要设置的变量")
        
        lines.extend([
            "",
            "# 提示信息",
            "echo '环境变量已加载'",
        ])
        
        content = "\n".join(lines) + "\n"
        SCRIPT_FILE.write_text(content)
        SCRIPT_FILE.chmod(0o755)
        
        return SCRIPT_FILE
    
    def generate_clear_script(self, keys_to_unset: List[str]) -> Path:
        """生成清空环境变量的脚本
        
        Args:
            keys_to_unset: 要unset的环境变量
            
        Returns:
            脚本文件路径
        """
        init_config_dir()
        
        lines = [
            "#!/bin/bash",
            "# 清空环境变量脚本",
            f"# 生成时间: {datetime.now().isoformat()}",
            "",
            "# 恢复/清空变量",
        ]
        
        for key in keys_to_unset:
            original = self._original_values.get(key)
            if original is None:
                lines.append(f"unset {key}")
            else:
                escaped_value = original.replace("'", "'\"'\"'")
                lines.append(f"export {key}='{escaped_value}'")
        
        lines.extend([
            "",
            "echo '环境变量已清空/恢复'",
        ])
        
        content = "\n".join(lines) + "\n"
        SCRIPT_FILE.write_text(content)
        SCRIPT_FILE.chmod(0o755)
        
        return SCRIPT_FILE


# ============================================================================
# 端口转发管理器（多平台）
# ============================================================================

class PortForwardManager(ConfigManager, ABC):
    """端口转发管理器基类"""
    
    @abstractmethod
    def is_available(self) -> bool:
        """检查当前平台是否可用"""
        pass
    
    @abstractmethod
    def get_current(self, raise_on_permission_error: bool = False) -> List[PortForward]:
        """获取当前端口转发规则
        
        Args:
            raise_on_permission_error: 如果为True，权限不足时抛出异常
                                        如果为False，权限不足时返回空列表并给出警告
        
        Returns:
            端口转发规则列表
        """
        pass
    
    @abstractmethod
    def cleanup(self) -> bool:
        """彻底清理所有规则（用于clean命令）
        
        包括:
        - 清空所有规则
        - 删除自定义链/表/anchor
        - 恢复系统原始状态
        
        Returns:
            是否清理成功
        """
        pass


class PfctlManager(PortForwardManager):
    """macOS pfctl 端口转发管理器"""
    
    ANCHOR = "env-switcher"
    
    def is_available(self) -> bool:
        return detect_os() == "macos"
    
    def get_current(self, raise_on_permission_error: bool = False) -> List[PortForward]:
        """获取当前规则
        
        Args:
            raise_on_permission_error: 如果为True，权限不足时抛出异常
                                        如果为False，权限不足时返回空列表并给出警告
        """
        try:
            ret, stdout, stderr = run_command(
                ["pfctl", "-s", "nat", "-a", self.ANCHOR],
                sudo=True, check=False
            )
            
            # 检查权限错误
            if ret != 0:
                if "Permission denied" in stderr or "you must be root" in stderr.lower():
                    if raise_on_permission_error:
                        raise PermissionError(
                            "权限不足，无法读取pfctl端口转发规则。\n"
                            "  建议使用 sudo 运行此命令。\n"
                            "  命令示例: sudo python3 env_switcher.py apply web-dev"
                        )
                    else:
                        # 返回空列表，但给出警告
                        print("  ⚠ 权限不足，无法读取pfctl端口转发规则")
                        print("    冲突检测可能不准确。建议使用 sudo 运行此命令。")
                        return []
            
            return self._parse_rules(stdout)
        except PermissionError:
            # 重新抛出权限错误
            raise
        except Exception as e:
            if raise_on_permission_error:
                raise
            return []
    
    def _parse_rules(self, output: str) -> List[PortForward]:
        """解析pfctl规则输出"""
        forwards = []
        for line in output.strip().split("\n"):
            if not line or "rdr" not in line:
                continue
            
            # 解析: rdr pass inet proto tcp from any to any port 80 -> 127.0.0.1 port 3000
            parts = line.split()
            protocol = "tcp"
            from_port = None
            to_ip = "127.0.0.1"
            to_port = None
            
            for i, part in enumerate(parts):
                if part == "proto" and i + 1 < len(parts):
                    protocol = parts[i + 1]
                if part == "port" and i + 1 < len(parts):
                    port_val = parts[i + 1]
                    if port_val.isdigit():
                        if from_port is None:
                            from_port = int(port_val)
                        else:
                            to_port = int(port_val)
                if part == "->" and i + 1 < len(parts):
                    to_ip = parts[i + 1]
            
            if from_port and to_port:
                forwards.append(PortForward(
                    protocol=protocol,
                    from_port=from_port,
                    to_ip=to_ip,
                    to_port=to_port
                ))
        
        return forwards
    
    def validate(self, config: Any, transaction: Transaction) -> None:
        """验证配置"""
        if os.geteuid() != 0:
            try:
                run_command(["pfctl", "-s", "info"], sudo=True, check=True)
            except RuntimeError:
                raise PermissionError("需要sudo权限配置pfctl端口转发")
    
    def apply(self, forwards: List[PortForward], transaction: Transaction) -> None:
        """应用端口转发规则"""
        if not forwards:
            return
        
        # 备份当前规则
        existing_rules = self.get_current()
        
        # 生成规则文件
        rules = []
        for fw in forwards:
            rule = (f"rdr pass inet proto {fw.protocol} from any to any "
                   f"port {fw.from_port} -> {fw.to_ip} port {fw.to_port}")
            rules.append(rule)
        
        rules_content = "\n".join(rules) + "\n" if rules else ""
        
        # 写入临时文件
        temp_file = Path("/tmp/env_switcher_pf.conf")
        with open(temp_file, "w") as f:
            f.write(rules_content)
        
        def rollback():
            # 恢复旧规则
            if existing_rules:
                old_rules = []
                for fw in existing_rules:
                    rule = (f"rdr pass inet proto {fw.protocol} from any to any "
                           f"port {fw.from_port} -> {fw.to_ip} port {fw.to_port}")
                    old_rules.append(rule)
                old_content = "\n".join(old_rules) + "\n"
                with open(temp_file, "w") as f:
                    f.write(old_content)
                run_command(["pfctl", "-a", self.ANCHOR, "-f", str(temp_file)], sudo=True, check=False)
            else:
                # 清空规则
                run_command(["pfctl", "-F", "nat", "-a", self.ANCHOR], sudo=True, check=False)
        
        transaction.add_rollback("恢复pfctl端口转发规则", rollback)
        
        # 启用pf（如果未启用）
        run_command(["pfctl", "-e"], sudo=True, check=False)
        
        # 应用规则
        run_command(["pfctl", "-a", self.ANCHOR, "-f", str(temp_file)], sudo=True, check=True)
        
        temp_file.unlink()
    
    def get_conflicts(self, forwards: List[PortForward]) -> List[str]:
        """检查端口转发冲突"""
        conflicts = []
        
        # 处理空列表情况
        if not forwards:
            return conflicts
        
        current = self.get_current()
        
        # 构建映射: (protocol, from_port) -> (to_ip, to_port)
        current_map: Dict[Tuple[str, int], Tuple[str, int]] = {}
        for fw in current:
            if not fw or not fw.protocol or not fw.from_port:
                continue
            key = (fw.protocol, fw.from_port)
            current_map[key] = (fw.to_ip, fw.to_port)
        
        for fw in forwards:
            if not fw or not fw.protocol or not fw.from_port:
                continue
            key = (fw.protocol, fw.from_port)
            if key in current_map:
                old_target = current_map[key]
                new_target = (fw.to_ip, fw.to_port)
                if old_target != new_target:
                    conflicts.append(
                        f"端口转发冲突: {fw.protocol} 端口 {fw.from_port} "
                        f"已转发到 {old_target[0]}:{old_target[1]}，"
                        f"新配置尝试转发到 {new_target[0]}:{new_target[1]}"
                    )
        
        return conflicts
    
    def cleanup(self) -> bool:
        """彻底清理pfctl anchor
        
        1. 清空anchor中的所有规则
        2. 删除anchor
        """
        try:
            # 1. 清空anchor规则
            run_command(
                ["pfctl", "-F", "nat", "-a", self.ANCHOR],
                sudo=True, check=False
            )
            
            # 2. 尝试删除anchor（某些pf版本不支持，但不报错）
            run_command(
                ["pfctl", "-X", self.ANCHOR],
                sudo=True, check=False
            )
            
            return True
        except Exception:
            return False


class IptablesManager(PortForwardManager):
    """Linux iptables 端口转发管理器"""
    
    CHAIN = "ENV_SWITCHER"
    
    def is_available(self) -> bool:
        if detect_os() != "linux":
            return False
        # 检查iptables是否可用
        ret, _, _ = run_command(["iptables", "--version"], check=False)
        return ret == 0
    
    def get_current(self, raise_on_permission_error: bool = False) -> List[PortForward]:
        """获取当前规则
        
        Args:
            raise_on_permission_error: 如果为True，权限不足时抛出异常
                                        如果为False，权限不足时返回空列表并给出警告
        """
        try:
            ret, stdout, stderr = run_command(
                ["iptables", "-t", "nat", "-L", self.CHAIN, "-n", "-v"],
                sudo=True, check=False
            )
            
            # 检查权限错误
            if ret != 0:
                if "Permission denied" in stderr or "you must be root" in stderr.lower():
                    if raise_on_permission_error:
                        raise PermissionError(
                            "权限不足，无法读取iptables端口转发规则。\n"
                            "  建议使用 sudo 运行此命令。\n"
                            "  命令示例: sudo python3 env_switcher.py apply web-dev"
                        )
                    else:
                        # 返回空列表，但给出警告
                        print("  ⚠ 权限不足，无法读取iptables端口转发规则")
                        print("    冲突检测可能不准确。建议使用 sudo 运行此命令。")
                        return []
            
            return self._parse_rules(stdout)
        except PermissionError:
            raise
        except Exception as e:
            if raise_on_permission_error:
                raise
            return []
    
    def _parse_rules(self, output: str) -> List[PortForward]:
        """解析iptables规则输出"""
        forwards = []
        for line in output.strip().split("\n"):
            if not line or line.startswith("Chain") or line.startswith(" pkts"):
                continue
            
            parts = line.split()
            if len(parts) < 10:
                continue
            
            # DNAT规则格式:
            # tcp  --  0.0.0.0/0  0.0.0.0/0  tcp dpt:80 to:127.0.0.1:3000
            
            protocol = parts[0].lower()
            dpt_match = None
            to_match = None
            
            for part in parts:
                if part.startswith("dpt:"):
                    dpt_match = part[4:]
                if part.startswith("to:"):
                    to_match = part[3:]
            
            if dpt_match and to_match:
                from_port = int(dpt_match)
                if ":" in to_match:
                    to_ip, to_port_str = to_match.rsplit(":", 1)
                    to_port = int(to_port_str)
                else:
                    to_ip = "127.0.0.1"
                    to_port = int(to_match)
                
                forwards.append(PortForward(
                    protocol=protocol,
                    from_port=from_port,
                    to_ip=to_ip,
                    to_port=to_port
                ))
        
        return forwards
    
    def _create_chain_if_not_exists(self):
        """创建自定义链（如果不存在）"""
        # 检查链是否存在
        ret, _, _ = run_command(
            ["iptables", "-t", "nat", "-L", self.CHAIN],
            sudo=True, check=False
        )
        if ret != 0:
            # 创建链
            run_command(["iptables", "-t", "nat", "-N", self.CHAIN], sudo=True, check=True)
            # 添加到PREROUTING
            run_command(
                ["iptables", "-t", "nat", "-A", "PREROUTING", "-j", self.CHAIN],
                sudo=True, check=True
            )
    
    def validate(self, config: Any, transaction: Transaction) -> None:
        """验证配置"""
        if os.geteuid() != 0:
            try:
                run_command(["iptables", "-L", "-n"], sudo=True, check=True)
            except RuntimeError:
                raise PermissionError("需要sudo权限配置iptables端口转发")
    
    def apply(self, forwards: List[PortForward], transaction: Transaction) -> None:
        """应用端口转发规则"""
        if not forwards:
            return
        
        # 确保链存在
        self._create_chain_if_not_exists()
        
        # 备份当前规则
        existing_rules = self.get_current()
        
        # 清空现有规则
        run_command(["iptables", "-t", "nat", "-F", self.CHAIN], sudo=True, check=True)
        
        def rollback():
            # 清空并恢复旧规则
            run_command(["iptables", "-t", "nat", "-F", self.CHAIN], sudo=True, check=False)
            for fw in existing_rules:
                rule = [
                    "iptables", "-t", "nat", "-A", self.CHAIN,
                    "-p", fw.protocol,
                    "--dport", str(fw.from_port),
                    "-j", "DNAT",
                    "--to-destination", f"{fw.to_ip}:{fw.to_port}"
                ]
                run_command(rule, sudo=True, check=False)
        
        transaction.add_rollback("恢复iptables端口转发规则", rollback)
        
        # 添加新规则
        for fw in forwards:
            rule = [
                "iptables", "-t", "nat", "-A", self.CHAIN,
                "-p", fw.protocol,
                "--dport", str(fw.from_port),
                "-j", "DNAT",
                "--to-destination", f"{fw.to_ip}:{fw.to_port}"
            ]
            run_command(rule, sudo=True, check=True)
    
    def cleanup(self) -> bool:
        """彻底清理iptables链
        
        1. 清空链中的所有规则
        2. 从PREROUTING移除引用
        3. 删除自定义链
        """
        try:
            # 1. 清空链规则
            run_command(
                ["iptables", "-t", "nat", "-F", self.CHAIN],
                sudo=True, check=False
            )
            
            # 2. 从PREROUTING移除引用（先检查是否存在）
            ret, _, _ = run_command(
                ["iptables", "-t", "nat", "-C", "PREROUTING", "-j", self.CHAIN],
                sudo=True, check=False
            )
            if ret == 0:
                # 存在则删除
                run_command(
                    ["iptables", "-t", "nat", "-D", "PREROUTING", "-j", self.CHAIN],
                    sudo=True, check=False
                )
            
            # 3. 删除自定义链（先检查是否存在）
            ret, _, _ = run_command(
                ["iptables", "-t", "nat", "-L", self.CHAIN],
                sudo=True, check=False
            )
            if ret == 0:
                # 存在则删除
                run_command(
                    ["iptables", "-t", "nat", "-X", self.CHAIN],
                    sudo=True, check=False
                )
            
            return True
        except Exception:
            return False
    
    def get_conflicts(self, forwards: List[PortForward]) -> List[str]:
        """检查端口转发冲突"""
        conflicts = []
        current = self.get_current()
        
        current_map: Dict[Tuple[str, int], Tuple[str, int]] = {}
        for fw in current:
            key = (fw.protocol, fw.from_port)
            current_map[key] = (fw.to_ip, fw.to_port)
        
        for fw in forwards:
            key = (fw.protocol, fw.from_port)
            if key in current_map:
                old_target = current_map[key]
                new_target = (fw.to_ip, fw.to_port)
                if old_target != new_target:
                    conflicts.append(
                        f"端口转发冲突: {fw.protocol} 端口 {fw.from_port} "
                        f"已转发到 {old_target[0]}:{old_target[1]}，"
                        f"新配置尝试转发到 {new_target[0]}:{new_target[1]}"
                    )
        
        return conflicts


class NftablesManager(PortForwardManager):
    """Linux nftables 端口转发管理器"""
    
    TABLE = "env_switcher"
    CHAIN = "port_forward"
    
    def is_available(self) -> bool:
        if detect_os() != "linux":
            return False
        ret, _, _ = run_command(["nft", "--version"], check=False)
        return ret == 0
    
    def get_current(self, raise_on_permission_error: bool = False) -> List[PortForward]:
        """获取当前规则
        
        Args:
            raise_on_permission_error: 如果为True，权限不足时抛出异常
                                        如果为False，权限不足时返回空列表并给出警告
        """
        try:
            ret, stdout, stderr = run_command(
                ["nft", "list", "table", "ip", self.TABLE],
                sudo=True, check=False
            )
            
            # 检查权限错误
            if ret != 0:
                if "Permission denied" in stderr or "you must be root" in stderr.lower():
                    if raise_on_permission_error:
                        raise PermissionError(
                            "权限不足，无法读取nftables端口转发规则。\n"
                            "  建议使用 sudo 运行此命令。\n"
                            "  命令示例: sudo python3 env_switcher.py apply web-dev"
                        )
                    else:
                        # 返回空列表，但给出警告
                        print("  ⚠ 权限不足，无法读取nftables端口转发规则")
                        print("    冲突检测可能不准确。建议使用 sudo 运行此命令。")
                        return []
            
            return self._parse_rules(stdout)
        except PermissionError:
            raise
        except Exception as e:
            if raise_on_permission_error:
                raise
            return []
    
    def _parse_rules(self, output: str) -> List[PortForward]:
        """解析nftables规则输出"""
        forwards = []
        # 解析 dnat proto tcp dport 80 counter packets 0 bytes 0 to 127.0.0.1:3000
        for match in re.finditer(
            r'dnat proto (\w+) dport (\d+) .*?to ([\d.]+):(\d+)',
            output
        ):
            protocol = match.group(1)
            from_port = int(match.group(2))
            to_ip = match.group(3)
            to_port = int(match.group(4))
            
            forwards.append(PortForward(
                protocol=protocol,
                from_port=from_port,
                to_ip=to_ip,
                to_port=to_port
            ))
        
        return forwards
    
    def _create_table_if_not_exists(self):
        """创建表和链（如果不存在）"""
        # 检查表是否存在
        ret, _, _ = run_command(
            ["nft", "list", "table", "ip", self.TABLE],
            sudo=True, check=False
        )
        if ret != 0:
            # 创建表
            run_command(["nft", "add", "table", "ip", self.TABLE], sudo=True, check=True)
            # 创建链（nat类型）
            run_command(
                ["nft", "add", "chain", "ip", self.TABLE, self.CHAIN,
                 "{ type nat hook prerouting priority dstnat; }"],
                sudo=True, check=True
            )
    
    def validate(self, config: Any, transaction: Transaction) -> None:
        """验证配置"""
        if os.geteuid() != 0:
            try:
                run_command(["nft", "list", "ruleset"], sudo=True, check=True)
            except RuntimeError:
                raise PermissionError("需要sudo权限配置nftables端口转发")
    
    def apply(self, forwards: List[PortForward], transaction: Transaction) -> None:
        """应用端口转发规则"""
        if not forwards:
            return
        
        self._create_table_if_not_exists()
        
        # 备份当前规则
        existing_rules = self.get_current()
        
        # 清空链
        run_command(
            ["nft", "flush", "chain", "ip", self.TABLE, self.CHAIN],
            sudo=True, check=True
        )
        
        def rollback():
            # 清空并恢复旧规则
            run_command(
                ["nft", "flush", "chain", "ip", self.TABLE, self.CHAIN],
                sudo=True, check=False
            )
            for fw in existing_rules:
                rule = [
                    "nft", "add", "rule", "ip", self.TABLE, self.CHAIN,
                    f"proto {fw.protocol} dport {fw.from_port}",
                    "dnat", f"to {fw.to_ip}:{fw.to_port}"
                ]
                run_command(rule, sudo=True, check=False)
        
        transaction.add_rollback("恢复nftables端口转发规则", rollback)
        
        # 添加新规则
        for fw in forwards:
            rule = [
                "nft", "add", "rule", "ip", self.TABLE, self.CHAIN,
                f"proto {fw.protocol} dport {fw.from_port}",
                "dnat", f"to {fw.to_ip}:{fw.to_port}"
            ]
            run_command(rule, sudo=True, check=True)
    
    def get_conflicts(self, forwards: List[PortForward]) -> List[str]:
        """检查端口转发冲突"""
        conflicts = []
        current = self.get_current()
        
        current_map: Dict[Tuple[str, int], Tuple[str, int]] = {}
        for fw in current:
            key = (fw.protocol, fw.from_port)
            current_map[key] = (fw.to_ip, fw.to_port)
        
        for fw in forwards:
            key = (fw.protocol, fw.from_port)
            if key in current_map:
                old_target = current_map[key]
                new_target = (fw.to_ip, fw.to_port)
                if old_target != new_target:
                    conflicts.append(
                        f"端口转发冲突: {fw.protocol} 端口 {fw.from_port} "
                        f"已转发到 {old_target[0]}:{old_target[1]}，"
                        f"新配置尝试转发到 {new_target[0]}:{new_target[1]}"
                    )
        
        return conflicts
    
    def cleanup(self) -> bool:
        """彻底清理nftables表
        
        1. 清空表中的所有规则
        2. 删除整个表
        """
        try:
            # 检查表是否存在
            ret, _, _ = run_command(
                ["nft", "list", "table", "ip", self.TABLE],
                sudo=True, check=False
            )
            if ret == 0:
                # 存在则删除整个表（这会同时删除所有链和规则）
                run_command(
                    ["nft", "delete", "table", "ip", self.TABLE],
                    sudo=True, check=False
                )
            
            return True
        except Exception:
            return False


def get_port_forward_manager() -> PortForwardManager:
    """获取适合当前平台的端口转发管理器"""
    # 按优先级尝试
    managers = [
        PfctlManager(),      # macOS
        NftablesManager(),   # Linux (优先)
        IptablesManager(),   # Linux (兼容)
    ]
    
    for manager in managers:
        if manager.is_available():
            return manager
    
    raise RuntimeError(f"不支持当前平台: {detect_os()}")


# ============================================================================
# 冲突检测器
# ============================================================================

class ConflictDetector:
    """配置冲突检测器"""
    
    def __init__(self):
        self.hosts_manager = HostsManager()
        self.env_manager = EnvVarManager()
        try:
            self.pf_manager = get_port_forward_manager()
        except Exception:
            self.pf_manager = None
    
    def check_all(self, profile: Profile) -> List[str]:
        """检查所有冲突"""
        conflicts = []
        
        # Hosts冲突
        conflicts.extend(self.hosts_manager.get_conflicts(profile.hosts))
        
        # 环境变量冲突
        conflicts.extend(self.env_manager.get_conflicts(profile.env_vars))
        
        # 端口转发冲突
        if self.pf_manager:
            conflicts.extend(self.pf_manager.get_conflicts(profile.port_forwards))
        
        return conflicts


# ============================================================================
# 备份管理器
# ============================================================================

@dataclass
class BackupEntry:
    """备份条目"""
    timestamp: str
    profile_name: Optional[str]
    hosts_entries: List[Dict]
    env_vars: List[Dict]
    port_forwards: List[Dict]


class BackupManager:
    """增量备份管理器"""
    
    def __init__(self):
        self.hosts_manager = HostsManager()
        try:
            self.pf_manager = get_port_forward_manager()
        except Exception:
            self.pf_manager = None
    
    def create_backup(self, profile_name: str) -> BackupEntry:
        """创建增量备份
        
        只备份当前由该profile管理的配置
        """
        hosts_entries = []
        env_vars = []
        port_forwards = []
        
        # 备份hosts
        managed_hosts = self.hosts_manager.get_managed_by_profile(profile_name)
        hosts_entries = [h.__dict__ for h in managed_hosts]
        
        # 备份端口转发
        if self.pf_manager:
            current_pf = self.pf_manager.get_current()
            port_forwards = [p.__dict__ for p in current_pf]
        
        return BackupEntry(
            timestamp=datetime.now().isoformat(),
            profile_name=profile_name,
            hosts_entries=hosts_entries,
            env_vars=env_vars,
            port_forwards=port_forwards
        )
    
    def save_backup_to_history(self, backup: BackupEntry):
        """保存备份到历史记录"""
        state = get_state()
        if "backup_history" not in state:
            state["backup_history"] = []
        
        state["backup_history"].append(backup.__dict__)
        
        # 只保留最近10个备份
        if len(state["backup_history"]) > 10:
            state["backup_history"] = state["backup_history"][-10:]
        
        save_state(state)
    
    def restore_backup(self, backup: BackupEntry) -> Tuple[List[HostsEntry], List[PortForward], List[EnvVar]]:
        """从备份恢复（完整的事务性恢复）
        
        Args:
            backup: 备份条目
            
        Returns:
            Tuple of (恢复的hosts条目, 恢复的端口转发规则, 恢复的环境变量)
        """
        restored_hosts = []
        restored_pf = []
        restored_env = []
        
        # 创建事务用于恢复
        transaction = Transaction(f"恢复备份: {backup.profile_name or 'unknown'}")
        
        try:
            # ====================================================================
            # 阶段1: 恢复hosts
            # ====================================================================
            if backup.hosts_entries:
                with transaction.step("恢复hosts条目"):
                    entries = [HostsEntry(**h) for h in backup.hosts_entries]
                    
                    # 注册回滚：移除刚恢复的条目
                    def rollback_hosts(entries_to_remove=entries):
                        # 移除带有当前profile标记的条目
                        for entry in entries_to_remove:
                            if entry.profile:
                                self.hosts_manager.remove_profile_entries(entry.profile)
                    
                    transaction.add_rollback("移除恢复的hosts条目", rollback_hosts)
                    
                    # 执行恢复
                    self.hosts_manager.restore_entries(entries)
                    restored_hosts = entries
                    print(f"  已恢复 {len(entries)} 条hosts配置")
            
            # ====================================================================
            # 阶段2: 恢复端口转发（完整事务支持）
            # ====================================================================
            if backup.port_forwards and self.pf_manager:
                with transaction.step("恢复端口转发规则"):
                    forwards = [PortForward(**p) for p in backup.port_forwards]
                    
                    # 先验证权限
                    try:
                        self.pf_manager.validate(forwards, transaction)
                    except PermissionError as e:
                        print(f"  ⚠ 恢复端口转发时权限不足")
                        print(f"    建议使用 sudo 运行: sudo python3 env-swithcer rollback")
                        print(f"    错误详情: {e}")
                        raise
                    except Exception as e:
                        print(f"  ⚠ 验证端口转发规则时出错: {e}")
                        raise
                    
                    # 应用规则（这会自动注册回滚）
                    self.pf_manager.apply(forwards, transaction)
                    restored_pf = forwards
                    print(f"  已恢复 {len(forwards)} 条端口转发规则")
            elif backup.port_forwards and not self.pf_manager:
                print(f"  ⚠ 端口转发管理器不可用，跳过端口转发恢复")
            
            # ====================================================================
            # 阶段3: 提交
            # ====================================================================
            transaction.state = TransactionState.COMMITTED
            
            # 恢复环境变量（生成export命令，仅记录）
            if backup.env_vars:
                restored_env = [EnvVar(**e) for e in backup.env_vars]
                print(f"  已记录 {len(restored_env)} 个环境变量配置（需要手动或通过eval加载）")
            
            return restored_hosts, restored_pf, restored_env
            
        except PermissionError as e:
            print(f"\n✗ 权限不足，恢复失败")
            print(f"  建议: 使用 sudo 运行此命令")
            print(f"  详情: {e}")
            
            # 执行回滚
            if transaction.state != TransactionState.COMMITTED:
                print(f"\n正在回滚已执行的操作...")
                transaction._rollback()
            
            return restored_hosts, restored_pf, restored_env
            
        except Exception as e:
            print(f"\n✗ 恢复失败: {e}")
            
            # 执行回滚
            if transaction.state != TransactionState.COMMITTED:
                print(f"\n正在回滚已执行的操作...")
                transaction._rollback()
            
            return restored_hosts, restored_pf, restored_env


# ============================================================================
# 主切换器
# ============================================================================

class EnvSwitcher:
    """环境切换器"""
    
    def __init__(self, eval_mode: bool = False, script_mode: bool = False):
        """
        Args:
            eval_mode: 是否为eval模式（输出export命令到stdout）
            script_mode: 是否为script模式（生成source脚本文件）
        """
        self.eval_mode = eval_mode
        self.script_mode = script_mode
        self.hosts_manager = HostsManager()
        self.env_manager = EnvVarManager()
        self.backup_manager = BackupManager()
        self.conflict_detector = ConflictDetector()
        
        try:
            self.pf_manager = get_port_forward_manager()
        except Exception as e:
            self.pf_manager = None
            self._pf_error = str(e)
    
    def list_profiles(self) -> List[str]:
        """列出所有配置档案"""
        if not PROFILES_DIR.exists():
            return []
        return [f.stem for f in PROFILES_DIR.glob("*.json")]
    
    def get_current_profile(self) -> Optional[str]:
        """获取当前活动的配置档案"""
        state = get_state()
        return state.get("current_profile")
    
    def show_profile(self, name: str):
        """显示配置档案详情"""
        try:
            profile = Profile.load(name)
        except ValueError as e:
            print(f"错误: {e}")
            return
        
        print(f"配置档案: {profile.name}")
        if profile.description:
            print(f"描述: {profile.description}")
        print()
        
        print(f"Hosts 条目 ({len(profile.hosts)}):")
        for h in profile.hosts:
            print(f"  {h.ip} -> {' '.join(h.hostnames)}")
        print()
        
        print(f"环境变量 ({len(profile.env_vars)}):")
        for e in profile.env_vars:
            print(f"  {e.key} = {e.value}")
        print()
        
        print(f"端口转发 ({len(profile.port_forwards)}):")
        for p in profile.port_forwards:
            print(f"  {p.protocol} :{p.from_port} -> {p.to_ip}:{p.to_port}")
    
    def _output_eval(self, command: str):
        """输出eval命令（仅在eval模式下）"""
        if self.eval_mode and command:
            # 输出到stdout供eval
            print(command)
    
    def apply_profile(self, profile_name: str, force: bool = False) -> bool:
        """应用配置档案（事务性）
        
        Args:
            profile_name: 配置档案名称
            force: 是否强制应用（忽略冲突）
        
        Returns:
            是否成功应用
        """
        # 加载配置档案
        try:
            profile = Profile.load(profile_name)
        except ValueError as e:
            print(f"错误: {e}")
            return False
        
        # 设置profile名称到所有条目
        for h in profile.hosts:
            h.profile = profile_name
        for e in profile.env_vars:
            e.profile = profile_name
        for p in profile.port_forwards:
            p.profile = profile_name
        
        # 检查冲突
        conflicts = self.conflict_detector.check_all(profile)
        if conflicts and not force:
            print("检测到配置冲突:")
            for c in conflicts:
                print(f"  - {c}")
            print("\n使用 --force 选项强制应用")
            return False
        
        # 获取当前状态
        state = get_state()
        current_profile = state.get("current_profile")
        
        # 创建事务
        transaction = Transaction(f"应用配置: {profile_name}")
        
        try:
            print(f"[事务开始] 应用配置档案: {profile_name}")
            
            # ====================================================================
            # 阶段1: 验证所有配置
            # ====================================================================
            print("\n[验证阶段]")
            
            with transaction.step("验证hosts配置"):
                self.hosts_manager.validate(profile.hosts, transaction)
            
            if profile.port_forwards:
                with transaction.step("验证端口转发配置"):
                    if not self.pf_manager:
                        raise RuntimeError(f"端口转发不可用: {self._pf_error}")
                    self.pf_manager.validate(profile.port_forwards, transaction)
            
            # ====================================================================
            # 阶段2: 应用配置
            # ====================================================================
            print("\n[应用阶段]")
            
            # 如果已有活动配置，需要先处理
            env_vars_to_unset: List[str] = []
            
            if current_profile:
                print(f"\n正在清理当前配置: {current_profile}")
                
                # 备份当前配置
                print("  备份当前状态...")
                backup = self.backup_manager.create_backup(current_profile)
                
                # 移除当前profile的hosts条目
                with transaction.step(f"移除 {current_profile} 的hosts条目"):
                    removed = self.hosts_manager.remove_profile_entries(current_profile)
                    
                    # 注册回滚：恢复这些条目
                    def rollback_hosts(entries=removed):
                        if entries:
                            self.hosts_manager.restore_entries(entries)
                    transaction.add_rollback(
                        f"恢复 {current_profile} 的hosts条目",
                        rollback_hosts
                    )
                
                # 记录需要unset的环境变量
                # 从状态中获取之前设置的变量
                active_entries = state.get("active_entries", {})
                prev_env_vars = active_entries.get("env_vars", [])
                env_vars_to_unset = [e["key"] for e in prev_env_vars]
            
            # 应用新配置
            
            # 1. Hosts
            if profile.hosts:
                with transaction.step(f"应用hosts配置 ({len(profile.hosts)} 条)"):
                    self.hosts_manager.apply(profile.hosts, transaction)
            
            # 2. 端口转发
            if profile.port_forwards and self.pf_manager:
                with transaction.step(f"应用端口转发 ({len(profile.port_forwards)} 条)"):
                    self.pf_manager.apply(profile.port_forwards, transaction)
            
            # 3. 环境变量（记录下来，最后输出export命令）
            if profile.env_vars:
                with transaction.step(f"记录环境变量 ({len(profile.env_vars)} 个)"):
                    self.env_manager.apply(profile.env_vars, transaction)
            
            # ====================================================================
            # 阶段3: 提交
            # ====================================================================
            print("\n[提交阶段]")
            
            # 生成环境变量命令
            export_cmd = ""
            if profile.env_vars:
                export_cmd = self.env_manager.generate_export_commands(profile.env_vars)
            
            # 如果有要unset的变量，生成unset命令
            unset_cmd = ""
            if env_vars_to_unset:
                # 先unset旧的，再set新的
                for key in env_vars_to_unset:
                    if key not in self.env_manager._original_values:
                        self.env_manager._original_values[key] = os.environ.get(key)
                unset_cmd = self.env_manager.generate_unset_commands(env_vars_to_unset)
            
            # 输出eval命令或生成source脚本
            full_env_cmd = ""
            if unset_cmd:
                full_env_cmd += unset_cmd + " "
            if export_cmd:
                full_env_cmd += export_cmd
            
            if self.eval_mode and full_env_cmd:
                self._output_eval(full_env_cmd)
            elif self.script_mode:
                # 生成source脚本
                script_path = self.env_manager.generate_source_script(
                    profile.env_vars,
                    env_vars_to_unset or None
                )
                print(f"\n✓ 环境变量脚本已生成: {script_path}")
                print("  请运行以下命令加载环境变量:")
                print(f"    source {script_path}")
            elif full_env_cmd and not self.eval_mode:
                print("\n提示: 要使环境变量在当前shell生效，请选择以下方式之一:")
                print(f"  方式1 (eval模式): eval \"$(python3 env-switcher apply {profile_name} --eval)\"")
                print(f"  方式2 (脚本模式): python3 env-switcher apply {profile_name} --script && source ~/.config/env-switcher/env.sh")
            
            # 更新状态
            state["current_profile"] = profile_name
            state["active_entries"] = {
                "hosts": [h.__dict__ for h in profile.hosts],
                "env_vars": [e.__dict__ for e in profile.env_vars],
                "port_forwards": [p.__dict__ for p in profile.port_forwards]
            }
            
            # 保存备份到历史
            if current_profile:
                self.backup_manager.save_backup_to_history(backup)
            
            save_state(state)
            
            transaction.state = TransactionState.COMMITTED
            print(f"\n✓ 配置档案 '{profile_name}' 已成功应用（事务已提交）")
            return True
            
        except Exception as e:
            print(f"\n✗ 应用失败，已回滚: {e}")
            return False
    
    def rollback(self) -> bool:
        """回切到上一状态"""
        state = get_state()
        current_profile = state.get("current_profile")
        
        if not current_profile:
            print("错误: 当前没有活动的配置档案")
            return False
        
        # 从备份历史获取最近的备份
        backup_history = state.get("backup_history", [])
        
        print(f"[回切开始] 从 {current_profile} 回切")
        
        # 创建事务
        transaction = Transaction(f"回切: {current_profile}")
        
        try:
            # 获取需要unset的环境变量
            active_entries = state.get("active_entries", {})
            env_vars = active_entries.get("env_vars", [])
            env_keys = [e["key"] for e in env_vars]
            
            # 1. 移除hosts条目
            with transaction.step(f"移除 {current_profile} 的hosts条目"):
                self.hosts_manager.remove_profile_entries(current_profile)
            
            # 2. 清空端口转发
            if self.pf_manager:
                with transaction.step("清空端口转发规则"):
                    self.pf_manager.apply([], transaction)
            
            # 3. 生成环境变量unset命令
            unset_cmd = ""
            if env_keys:
                for key in env_keys:
                    if key not in self.env_manager._original_values:
                        self.env_manager._original_values[key] = os.environ.get(key)
                unset_cmd = self.env_manager.generate_unset_commands(env_keys)
            
            if self.eval_mode and unset_cmd:
                self._output_eval(unset_cmd)
            elif self.script_mode:
                # 生成清空脚本
                script_path = self.env_manager.generate_clear_script(env_keys)
                print(f"\n✓ 环境变量清空脚本已生成: {script_path}")
                print("  请运行以下命令恢复环境变量:")
                print(f"    source {script_path}")
            elif unset_cmd:
                print("\n提示: 要恢复/清空环境变量，请选择以下方式之一:")
                print(f"  方式1 (eval模式): eval \"$(python3 env-switcher rollback --eval)\"")
                print(f"  方式2 (脚本模式): python3 env-switcher rollback --script && source ~/.config/env-switcher/env.sh")
            
            # 更新状态
            state["current_profile"] = None
            state["active_entries"] = {"hosts": [], "env_vars": [], "port_forwards": []}
            save_state(state)
            
            print("\n✓ 已成功回切")
            return True
            
        except Exception as e:
            print(f"\n✗ 回切失败: {e}")
            return False
    
    def status(self):
        """显示当前状态"""
        state = get_state()
        current_profile = state.get("current_profile")
        
        print("当前状态:")
        if current_profile:
            print(f"  当前配置档案: {current_profile}")
        else:
            print("  未应用任何配置档案")
        
        # 显示活动条目
        active = state.get("active_entries", {})
        hosts = active.get("hosts", [])
        env_vars = active.get("env_vars", [])
        port_forwards = active.get("port_forwards", [])
        
        print(f"\n活动配置:")
        print(f"  Hosts 条目: {len(hosts)} 条")
        for h in hosts:
            print(f"    {h['ip']} -> {' '.join(h['hostnames'])}")
        
        print(f"  环境变量: {len(env_vars)} 个")
        for e in env_vars:
            print(f"    {e['key']} = {e['value']}")
        
        print(f"  端口转发: {len(port_forwards)} 条")
        for p in port_forwards:
            print(f"    {p['protocol']} :{p['from_port']} -> {p['to_ip']}:{p['to_port']}")
        
        # 显示备份历史
        history = state.get("backup_history", [])
        if history:
            print(f"\n备份历史 ({len(history)} 条):")
            for i, b in enumerate(reversed(history[-5:])):
                print(f"  [{len(history)-i-1}] {b['timestamp']} - {b.get('profile_name', 'unknown')}")
    
    def create_sample_profiles(self):
        """创建示例配置档案"""
        # Web开发环境
        web_dev = Profile("web-dev")
        web_dev.description = "Web开发环境配置"
        web_dev.hosts = [
            HostsEntry(ip="127.0.0.1", hostnames=["local.dev", "api.local.dev"]),
            HostsEntry(ip="192.168.1.100", hostnames=["db.local"])
        ]
        web_dev.env_vars = [
            EnvVar(key="NODE_ENV", value="development"),
            EnvVar(key="API_BASE_URL", value="http://local.dev:3000"),
            EnvVar(key="DB_HOST", value="db.local"),
            EnvVar(key="DB_PORT", value="5432"),
            EnvVar(key="DEBUG", value="app:*")
        ]
        web_dev.port_forwards = [
            PortForward(protocol="tcp", from_port=80, to_ip="127.0.0.1", to_port=3000),
            PortForward(protocol="tcp", from_port=443, to_ip="127.0.0.1", to_port=3443)
        ]
        web_dev.save()
        
        # API测试环境
        api_test = Profile("api-test")
        api_test.description = "API测试环境配置"
        api_test.hosts = [
            HostsEntry(ip="127.0.0.1", hostnames=["test-api.local"]),
            HostsEntry(ip="10.0.0.50", hostnames=["redis.test", "mq.test"])
        ]
        api_test.env_vars = [
            EnvVar(key="NODE_ENV", value="test"),
            EnvVar(key="API_BASE_URL", value="http://test-api.local:8080"),
            EnvVar(key="REDIS_HOST", value="redis.test"),
            EnvVar(key="REDIS_PORT", value="6379"),
            EnvVar(key="LOG_LEVEL", value="debug")
        ]
        api_test.port_forwards = [
            PortForward(protocol="tcp", from_port=8080, to_ip="127.0.0.1", to_port=5000),
            PortForward(protocol="tcp", from_port=6379, to_ip="10.0.0.50", to_port=6379)
        ]
        api_test.save()
        
        # 生产环境模拟
        prod_sim = Profile("prod-sim")
        prod_sim.description = "生产环境模拟配置"
        prod_sim.hosts = [
            HostsEntry(ip="127.0.0.1", hostnames=["prod-sim.local"])
        ]
        prod_sim.env_vars = [
            EnvVar(key="NODE_ENV", value="production"),
            EnvVar(key="API_BASE_URL", value="https://prod-sim.local"),
            EnvVar(key="LOG_LEVEL", value="error"),
            EnvVar(key="CACHE_ENABLED", value="true")
        ]
        prod_sim.port_forwards = [
            PortForward(protocol="tcp", from_port=80, to_ip="127.0.0.1", to_port=8080),
            PortForward(protocol="tcp", from_port=443, to_ip="127.0.0.1", to_port=8443)
        ]
        prod_sim.save()
        
        print("已创建示例配置档案:")
        print("  - web-dev: Web开发环境")
        print("  - api-test: API测试环境")
        print("  - prod-sim: 生产环境模拟")
    
    def clean_all(self, force: bool = False) -> bool:
        """清理所有配置（危险操作）
        
        此操作会:
        1. 移除当前活动profile的hosts条目
        2. 彻底清理端口转发规则（删除iptables链/nftables表/pf anchor）
        3. 删除所有配置档案
        4. 删除状态文件
        5. 删除备份历史
        6. 删除环境变量脚本
        
        Args:
            force: 是否强制清理（不询问确认）
            
        Returns:
            是否成功清理
        """
        # 获取当前状态
        state = get_state()
        current_profile = state.get("current_profile")
        
        # 确认操作
        if not force:
            print("=" * 60)
            print("警告: 此操作将删除所有配置档案和状态！")
            print("=" * 60)
            if current_profile:
                print(f"当前活动配置: {current_profile}")
            print(f"配置目录: {CONFIG_DIR}")
            print()
            
            response = input("确定要继续吗？输入 'yes' 确认: ").strip().lower()
            if response != "yes":
                print("操作已取消")
                return False
        
        print("\n[清理开始]")
        
        try:
            # 1. 移除当前profile的hosts条目
            if current_profile:
                try:
                    self.hosts_manager.remove_profile_entries(current_profile)
                    print(f"  ✓ 已移除hosts条目")
                except PermissionError as e:
                    print(f"  ⚠ 移除hosts条目时权限不足: {e}")
                    print(f"    建议使用 sudo 运行: sudo python3 env_switcher clean")
                except Exception as e:
                    print(f"  ⚠ 移除hosts条目时出错: {e}")
            
            # 2. 彻底清理端口转发（调用cleanup方法，删除链/表/anchor）
            if self.pf_manager:
                try:
                    # 先尝试用cleanup方法彻底清理
                    manager_name = type(self.pf_manager).__name__
                    print(f"  正在清理端口转发 ({manager_name})...")
                    success = self.pf_manager.cleanup()
                    if success:
                        print(f"  ✓ 已清理端口转发规则")
                    else:
                        print(f"  ⚠ 清理端口转发时出现问题（可能规则已不存在）")
                except PermissionError as e:
                    print(f"  ⚠ 清理端口转发时权限不足: {e}")
                    print(f"    建议使用 sudo 运行: sudo python3 env_switcher clean")
                except Exception as e:
                    print(f"  ⚠ 清理端口转发时出错: {e}")
            
            # 3. 删除配置目录（危险操作）
            print("  正在删除配置目录...")
            if CONFIG_DIR.exists():
                try:
                    shutil.rmtree(CONFIG_DIR)
                    print(f"  ✓ 已删除配置目录")
                except Exception as e:
                    print(f"  ⚠ 删除配置目录时出错: {e}")
            
            print("\n✓ 清理完成！")
            print(f"  已删除: {CONFIG_DIR}")
            print("\n提示: 如果端口转发规则未完全清理，可能需要手动检查:")
            if detect_os() == "macos":
                print("  - pfctl: sudo pfctl -s nat -a env-switcher")
            else:
                print("  - iptables: sudo iptables -t nat -L ENV_SWITCHER")
                print("  - nftables: sudo nft list table ip env_switcher")
            
            return True
            
        except Exception as e:
            print(f"\n✗ 清理过程中出错: {e}")
            return False


# ============================================================================
# 命令行界面
# ============================================================================

def check_platform_support():
    """检查平台支持"""
    os_type = detect_os()
    if os_type == "windows":
        print("错误: 抱歉，Windows平台当前不支持此工具")
        print("原因: 端口转发配置(netsh)和hosts路径与Unix系统不同")
        print("建议: 在Windows上可以使用WSL来运行此工具")
        sys.exit(1)
    return os_type


def main():
    """主函数"""
    # 检查平台支持
    check_platform_support()
    
    init_config_dir()
    
    parser = argparse.ArgumentParser(
        description="环境切换工具 v2 - 管理多个项目的开发环境配置",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
重要提示:
  环境变量有两种加载方式:
    方式1 (eval模式，推荐):
      eval "$(python3 env_switcher apply <profile> --eval)"
      eval "$(python3 env_switcher rollback --eval)"
    
    方式2 (脚本模式):
      python3 env_switcher apply <profile> --script
      source ~/.config/env-switcher/env.sh

示例用法:
  env-switcher list                    # 列出所有配置档案
  env-switcher show web-dev            # 显示配置档案详情
  env-switcher apply web-dev           # 应用配置（环境变量需手动加载）
  eval "$(env-switcher apply web-dev --eval)"  # 应用配置并自动注入环境变量
  env-switcher apply web-dev --force   # 强制应用（忽略冲突）
  env-switcher apply web-dev --script  # 生成source脚本
  env-switcher rollback --eval         # 回切并自动unset环境变量
  env-switcher status                  # 显示当前状态
  env-switcher init-samples            # 创建示例配置档案
  env-switcher clean                   # 清理所有配置（危险操作）
        """
    )
    
    subparsers = parser.add_subparsers(dest="command", help="可用命令")
    
    # 通用参数：eval模式
    parser.add_argument(
        "--eval", "-e",
        action="store_true",
        dest="eval_mode",
        help="eval模式：输出export命令到stdout，供shell eval执行"
    )
    
    # 通用参数：script模式
    parser.add_argument(
        "--script", "-s",
        action="store_true",
        dest="script_mode",
        help="script模式：生成source脚本文件，用户只需source一次"
    )
    
    # list 命令
    subparsers.add_parser("list", help="列出所有配置档案")
    
    # show 命令
    show_parser = subparsers.add_parser("show", help="显示配置档案详情")
    show_parser.add_argument("profile", help="配置档案名称")
    
    # clean 命令
    clean_parser = subparsers.add_parser("clean", help="清理所有配置（危险操作）")
    clean_parser.add_argument(
        "--force", "-f",
        action="store_true",
        help="强制清理，不询问确认"
    )
    
    # apply 命令
    apply_parser = subparsers.add_parser("apply", help="应用配置档案")
    apply_parser.add_argument("profile", help="配置档案名称")
    apply_parser.add_argument(
        "--force", "-f",
        action="store_true",
        help="强制应用（忽略冲突检测）"
    )
    apply_parser.add_argument(
        "--eval", "-e",
        action="store_true",
        dest="eval_mode",
        help="eval模式：输出export命令到stdout"
    )
    
    # rollback 命令
    rollback_parser = subparsers.add_parser("rollback", help="回切到上一状态")
    rollback_parser.add_argument(
        "--eval", "-e",
        action="store_true",
        dest="eval_mode",
        help="eval模式：输出unset命令到stdout"
    )
    
    # status 命令
    subparsers.add_parser("status", help="显示当前状态")
    
    # init-samples 命令
    subparsers.add_parser("init-samples", help="创建示例配置档案")
    
    args = parser.parse_args()
    
    # 创建切换器实例
    eval_mode = getattr(args, 'eval_mode', False)
    script_mode = getattr(args, 'script_mode', False)
    switcher = EnvSwitcher(eval_mode=eval_mode, script_mode=script_mode)
    
    if args.command == "list":
        profiles = switcher.list_profiles()
        current = switcher.get_current_profile()
        
        if not profiles:
            print("没有可用的配置档案")
            print("使用 'env-switcher init-samples' 创建示例配置")
        else:
            print("可用的配置档案:")
            for p in profiles:
                marker = "✓" if p == current else " "
                print(f"  {marker} {p}")
            if current:
                print(f"\n当前使用: {current}")
    
    elif args.command == "show":
        switcher.show_profile(args.profile)
    
    elif args.command == "apply":
        switcher.apply_profile(args.profile, args.force)
    
    elif args.command == "rollback":
        switcher.rollback()
    
    elif args.command == "status":
        switcher.status()
    
    elif args.command == "init-samples":
        switcher.create_sample_profiles()
    
    elif args.command == "clean":
        switcher.clean_all(force=getattr(args, 'force', False))
    
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
