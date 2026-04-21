#!/usr/bin/env python3
"""
环境切换工具 - 用于在不同项目间切换开发环境配置
支持hosts映射、环境变量、端口转发的统一管理
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any

# 配置文件路径
CONFIG_DIR = Path.home() / ".config" / "env-switcher"
PROFILES_DIR = CONFIG_DIR / "profiles"
BACKUPS_DIR = CONFIG_DIR / "backups"
STATE_FILE = CONFIG_DIR / "state.json"

# 系统文件路径
HOSTS_FILE = Path("/etc/hosts")


def init_config_dir():
    """初始化配置目录"""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists():
        with open(STATE_FILE, "w") as f:
            json.dump({"current_profile": None, "backup_files": []}, f, indent=2)


def get_state() -> Dict:
    """获取当前状态"""
    with open(STATE_FILE, "r") as f:
        return json.load(f)


def save_state(state: Dict):
    """保存状态"""
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


class HostsManager:
    """Hosts文件管理类"""

    def __init__(self):
        self.markers = {
            "start": "# === ENV-SWITCHER START ===",
            "end": "# === ENV-SWITCHER END ==="
        }

    def read_hosts(self) -> List[str]:
        """读取hosts文件"""
        with open(HOSTS_FILE, "r") as f:
            return f.readlines()

    def write_hosts(self, lines: List[str]):
        """写入hosts文件（需要管理员权限）"""
        content = "".join(lines)
        temp_file = Path("/tmp/hosts_temp")
        with open(temp_file, "w") as f:
            f.write(content)
        # 使用sudo复制到/etc/hosts
        subprocess.run(["sudo", "cp", str(temp_file), str(HOSTS_FILE)], check=True)
        temp_file.unlink()

    def get_current_entries(self) -> List[Dict]:
        """获取当前由env-switcher管理的hosts条目"""
        lines = self.read_hosts()
        entries = []
        in_section = False
        
        for line in lines:
            stripped = line.strip()
            if stripped == self.markers["start"]:
                in_section = True
                continue
            if stripped == self.markers["end"]:
                in_section = False
                continue
            if in_section and stripped and not stripped.startswith("#"):
                parts = stripped.split()
                if len(parts) >= 2:
                    entries.append({
                        "ip": parts[0],
                        "hostnames": parts[1:]
                    })
        return entries

    def add_entries(self, entries: List[Dict]):
        """添加hosts条目"""
        lines = self.read_hosts()
        
        # 检查是否已有标记段
        start_idx = None
        end_idx = None
        for i, line in enumerate(lines):
            if line.strip() == self.markers["start"]:
                start_idx = i
            if line.strip() == self.markers["end"]:
                end_idx = i
        
        # 构建新的条目
        new_lines = []
        if start_idx is not None and end_idx is not None:
            # 替换现有段
            new_lines = lines[:start_idx + 1]
        else:
            # 添加新段
            new_lines = lines
            if new_lines and not new_lines[-1].endswith("\n"):
                new_lines.append("\n")
            new_lines.append(f"{self.markers['start']}\n")
        
        # 添加条目
        for entry in entries:
            hostnames_str = " ".join(entry["hostnames"])
            new_lines.append(f"{entry['ip']}\t{hostnames_str}\n")
        
        if start_idx is not None and end_idx is not None:
            new_lines.append(f"{self.markers['end']}\n")
            new_lines.extend(lines[end_idx + 1:])
        else:
            new_lines.append(f"{self.markers['end']}\n")
        
        self.write_hosts(new_lines)

    def remove_entries(self):
        """移除由env-switcher管理的所有hosts条目"""
        lines = self.read_hosts()
        
        start_idx = None
        end_idx = None
        for i, line in enumerate(lines):
            if line.strip() == self.markers["start"]:
                start_idx = i
            if line.strip() == self.markers["end"]:
                end_idx = i
        
        if start_idx is not None and end_idx is not None:
            # 移除标记段
            new_lines = lines[:start_idx] + lines[end_idx + 1:]
            self.write_hosts(new_lines)

    def backup(self) -> Path:
        """备份当前hosts文件"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_file = BACKUPS_DIR / f"hosts_{timestamp}"
        shutil.copy2(HOSTS_FILE, backup_file)
        return backup_file

    def restore(self, backup_file: Path):
        """从备份恢复hosts文件"""
        if backup_file.exists():
            subprocess.run(["sudo", "cp", str(backup_file), str(HOSTS_FILE)], check=True)


class EnvVarManager:
    """环境变量管理类"""

    def __init__(self):
        self.env_file = CONFIG_DIR / "current_env.sh"
        self.export_marker = "# === ENV-SWITCHER EXPORT ==="

    def set_variables(self, variables: Dict[str, str]):
        """设置环境变量（写入导出脚本）"""
        lines = [f"{self.export_marker}\n"]
        for key, value in variables.items():
            # 处理值中的特殊字符
            escaped_value = value.replace("'", "'\"'\"'")
            lines.append(f"export {key}='{escaped_value}'\n")
        
        with open(self.env_file, "w") as f:
            f.writelines(lines)
        
        print(f"环境变量已写入 {self.env_file}")
        print(f"请运行: source {self.env_file} 来应用环境变量")

    def get_current_variables(self) -> Dict[str, str]:
        """获取当前由env-switcher管理的环境变量"""
        if not self.env_file.exists():
            return {}
        
        variables = {}
        with open(self.env_file, "r") as f:
            lines = f.readlines()
        
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("export "):
                # 解析 export KEY='value' 格式
                part = stripped[7:]  # 移除 "export "
                if "=" in part:
                    key, value = part.split("=", 1)
                    # 移除引号
                    value = value.strip("'\"")
                    variables[key] = value
        
        return variables

    def clear_variables(self):
        """清除环境变量配置"""
        if self.env_file.exists():
            self.env_file.unlink()

    def backup(self) -> Optional[Path]:
        """备份当前环境变量配置"""
        if not self.env_file.exists():
            return None
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_file = BACKUPS_DIR / f"env_{timestamp}.sh"
        shutil.copy2(self.env_file, backup_file)
        return backup_file

    def restore(self, backup_file: Path):
        """从备份恢复环境变量"""
        if backup_file.exists():
            shutil.copy2(backup_file, self.env_file)


class PortForwardManager:
    """端口转发管理类（macOS pfctl）"""

    def __init__(self):
        self.pf_anchor = "env-switcher"
        self.pf_conf_file = CONFIG_DIR / "pf_rules.conf"
        self.marker = f"# === ENV-SWITCHER PORT FORWARD ==="

    def _get_pf_rules(self) -> List[str]:
        """获取当前pf规则"""
        try:
            result = subprocess.run(
                ["sudo", "pfctl", "-s", "nat", "-a", self.pf_anchor],
                capture_output=True,
                text=True
            )
            return result.stdout.strip().split("\n") if result.stdout.strip() else []
        except Exception:
            return []

    def _apply_pf_rules(self, rules: List[str]):
        """应用pf规则"""
        # 写入规则文件
        with open(self.pf_conf_file, "w") as f:
            f.write(f"{self.marker}\n")
            for rule in rules:
                f.write(f"{rule}\n")
        
        # 启用pf（如果未启用）
        subprocess.run(["sudo", "pfctl", "-e"], capture_output=True)
        
        # 清空现有规则
        subprocess.run(
            ["sudo", "pfctl", "-F", "nat", "-a", self.pf_anchor],
            capture_output=True
        )
        
        # 加载新规则
        subprocess.run(
            ["sudo", "pfctl", "-a", self.pf_anchor, "-f", str(self.pf_conf_file)],
            check=True
        )

    def add_forwards(self, forwards: List[Dict]):
        """添加端口转发规则"""
        rules = []
        for fw in forwards:
            protocol = fw.get("protocol", "tcp")
            from_port = fw["from_port"]
            to_ip = fw.get("to_ip", "127.0.0.1")
            to_port = fw["to_port"]
            
            # 创建pf规则
            rule = f"rdr pass inet proto {protocol} from any to any port {from_port} -> {to_ip} port {to_port}"
            rules.append(rule)
        
        self._apply_pf_rules(rules)
        print(f"已添加 {len(rules)} 条端口转发规则")

    def get_current_forwards(self) -> List[Dict]:
        """获取当前端口转发规则"""
        rules = self._get_pf_rules()
        forwards = []
        
        for rule in rules:
            if "rdr" in rule and "port" in rule:
                # 解析pf规则
                parts = rule.split()
                protocol = "tcp"
                if "proto" in parts:
                    proto_idx = parts.index("proto")
                    if proto_idx + 1 < len(parts):
                        protocol = parts[proto_idx + 1]
                
                # 提取端口
                from_port = None
                to_port = None
                to_ip = "127.0.0.1"
                
                for i, part in enumerate(parts):
                    if part == "port" and i + 1 < len(parts):
                        if from_port is None:
                            from_port = parts[i + 1]
                        else:
                            to_port = parts[i + 1]
                    if part == "->" and i + 1 < len(parts):
                        to_ip = parts[i + 1]
                
                if from_port and to_port:
                    forwards.append({
                        "protocol": protocol,
                        "from_port": int(from_port),
                        "to_ip": to_ip,
                        "to_port": int(to_port)
                    })
        
        return forwards

    def clear_forwards(self):
        """清除所有端口转发规则"""
        subprocess.run(
            ["sudo", "pfctl", "-F", "nat", "-a", self.pf_anchor],
            capture_output=True
        )
        if self.pf_conf_file.exists():
            self.pf_conf_file.unlink()

    def backup(self) -> List[Dict]:
        """备份当前端口转发规则（返回规则列表）"""
        return self.get_current_forwards()

    def restore(self, rules: List[Dict]):
        """恢复端口转发规则"""
        if rules:
            self.add_forwards(rules)
        else:
            self.clear_forwards()


class Profile:
    """配置档案类"""

    def __init__(self, name: str):
        self.name = name
        self.file = PROFILES_DIR / f"{name}.json"
        self.data = self._load()

    def _load(self) -> Dict:
        """加载配置档案"""
        if self.file.exists():
            with open(self.file, "r") as f:
                return json.load(f)
        return {
            "name": self.name,
            "hosts": [],
            "env_vars": {},
            "port_forwards": [],
            "description": ""
        }

    def save(self):
        """保存配置档案"""
        with open(self.file, "w") as f:
            json.dump(self.data, f, indent=2, ensure_ascii=False)

    def get_hosts(self) -> List[Dict]:
        """获取hosts配置"""
        return self.data.get("hosts", [])

    def get_env_vars(self) -> Dict[str, str]:
        """获取环境变量配置"""
        return self.data.get("env_vars", {})

    def get_port_forwards(self) -> List[Dict]:
        """获取端口转发配置"""
        return self.data.get("port_forwards", [])


class ConflictDetector:
    """配置冲突检测器"""

    def __init__(self):
        self.hosts_manager = HostsManager()
        self.env_var_manager = EnvVarManager()
        self.port_forward_manager = PortForwardManager()

    def check_hosts_conflicts(self, new_entries: List[Dict]) -> List[str]:
        """检查hosts冲突"""
        conflicts = []
        current_entries = self.hosts_manager.get_current_entries()
        
        # 检查新条目是否有冲突
        for new_entry in new_entries:
            new_ip = new_entry["ip"]
            new_hostnames = set(new_entry["hostnames"])
            
            for current_entry in current_entries:
                current_ip = current_entry["ip"]
                current_hostnames = set(current_entry["hostnames"])
                
                # 检查相同hostname但不同IP的冲突
                common_hostnames = new_hostnames & current_hostnames
                if common_hostnames and new_ip != current_ip:
                    conflicts.append(
                        f"Hosts冲突: 主机名 {common_hostnames} 已映射到 {current_ip}，新配置尝试映射到 {new_ip}"
                    )
        
        return conflicts

    def check_env_var_conflicts(self, new_vars: Dict[str, str]) -> List[str]:
        """检查环境变量冲突"""
        conflicts = []
        current_vars = self.env_var_manager.get_current_variables()
        
        for key, new_value in new_vars.items():
            if key in current_vars:
                old_value = current_vars[key]
                if old_value != new_value:
                    conflicts.append(
                        f"环境变量冲突: {key} 当前值为 '{old_value}'，新值为 '{new_value}'"
                    )
        
        return conflicts

    def check_port_forward_conflicts(self, new_forwards: List[Dict]) -> List[str]:
        """检查端口转发冲突"""
        conflicts = []
        current_forwards = self.port_forward_manager.get_current_forwards()
        
        # 创建当前转发的映射表 (协议+源端口 -> 目标)
        current_map = {}
        for fw in current_forwards:
            key = (fw["protocol"], fw["from_port"])
            current_map[key] = (fw["to_ip"], fw["to_port"])
        
        for new_fw in new_forwards:
            key = (new_fw.get("protocol", "tcp"), new_fw["from_port"])
            if key in current_map:
                old_target = current_map[key]
                new_target = (new_fw.get("to_ip", "127.0.0.1"), new_fw["to_port"])
                if old_target != new_target:
                    conflicts.append(
                        f"端口转发冲突: {key[0]} 端口 {key[1]} 已转发到 {old_target[0]}:{old_target[1]}，新配置尝试转发到 {new_target[0]}:{new_target[1]}"
                    )
        
        return conflicts

    def check_all_conflicts(self, profile: Profile) -> Dict[str, List[str]]:
        """检查所有配置冲突"""
        return {
            "hosts": self.check_hosts_conflicts(profile.get_hosts()),
            "env_vars": self.check_env_var_conflicts(profile.get_env_vars()),
            "port_forwards": self.check_port_forward_conflicts(profile.get_port_forwards())
        }


class Switcher:
    """环境切换器"""

    def __init__(self):
        self.hosts_manager = HostsManager()
        self.env_var_manager = EnvVarManager()
        self.port_forward_manager = PortForwardManager()
        self.conflict_detector = ConflictDetector()

    def list_profiles(self) -> List[str]:
        """列出所有可用的配置档案"""
        if not PROFILES_DIR.exists():
            return []
        return [f.stem for f in PROFILES_DIR.glob("*.json")]

    def get_current_profile(self) -> Optional[str]:
        """获取当前使用的配置档案名称"""
        state = get_state()
        return state.get("current_profile")

    def backup_current_state(self) -> Dict:
        """备份当前状态"""
        backup_info = {
            "timestamp": datetime.now().isoformat(),
            "hosts_backup": None,
            "env_backup": None,
            "port_forwards_backup": None
        }
        
        # 备份hosts
        backup_info["hosts_backup"] = str(self.hosts_manager.backup())
        
        # 备份环境变量
        env_backup = self.env_var_manager.backup()
        if env_backup:
            backup_info["env_backup"] = str(env_backup)
        
        # 备份端口转发
        backup_info["port_forwards_backup"] = self.port_forward_manager.backup()
        
        return backup_info

    def apply_profile(self, profile_name: str, force: bool = False) -> bool:
        """应用配置档案"""
        profile = Profile(profile_name)
        if not profile.file.exists():
            print(f"错误: 配置档案 '{profile_name}' 不存在")
            return False
        
        # 检查冲突
        conflicts = self.conflict_detector.check_all_conflicts(profile)
        has_conflicts = any(conflicts.values())
        
        if has_conflicts and not force:
            print("检测到配置冲突:")
            for category, conflict_list in conflicts.items():
                for conflict in conflict_list:
                    print(f"  - {conflict}")
            print("\n使用 --force 选项强制应用（将覆盖冲突配置）")
            return False
        
        # 获取当前状态
        state = get_state()
        current_profile = state.get("current_profile")
        
        # 如果已有活动配置，先清理
        if current_profile:
            print(f"正在清理当前配置: {current_profile}")
            self._cleanup_current()
        
        # 备份当前状态
        print("正在备份当前状态...")
        backup_info = self.backup_current_state()
        
        # 应用新配置
        print(f"正在应用配置档案: {profile_name}")
        
        # 应用hosts
        hosts = profile.get_hosts()
        if hosts:
            print(f"  应用hosts配置 ({len(hosts)} 条)...")
            self.hosts_manager.add_entries(hosts)
        
        # 应用环境变量
        env_vars = profile.get_env_vars()
        if env_vars:
            print(f"  应用环境变量 ({len(env_vars)} 个)...")
            self.env_var_manager.set_variables(env_vars)
        
        # 应用端口转发
        port_forwards = profile.get_port_forwards()
        if port_forwards:
            print(f"  应用端口转发 ({len(port_forwards)} 条)...")
            self.port_forward_manager.add_forwards(port_forwards)
        
        # 更新状态
        state["current_profile"] = profile_name
        state["last_backup"] = backup_info
        
        # 保存备份历史
        if "backup_files" not in state:
            state["backup_files"] = []
        state["backup_files"].append(backup_info)
        
        save_state(state)
        
        print(f"\n✓ 配置档案 '{profile_name}' 已成功应用")
        return True

    def _cleanup_current(self):
        """清理当前配置"""
        self.hosts_manager.remove_entries()
        self.env_var_manager.clear_variables()
        self.port_forward_manager.clear_forwards()

    def rollback(self) -> bool:
        """回切到上一状态"""
        state = get_state()
        last_backup = state.get("last_backup")
        
        if not last_backup:
            print("错误: 没有可回切的备份")
            return False
        
        print("正在回切到上一状态...")
        
        # 清理当前配置
        self._cleanup_current()
        
        # 恢复hosts
        hosts_backup = last_backup.get("hosts_backup")
        if hosts_backup and Path(hosts_backup).exists():
            print("  恢复hosts配置...")
            self.hosts_manager.restore(Path(hosts_backup))
        
        # 恢复环境变量
        env_backup = last_backup.get("env_backup")
        if env_backup and Path(env_backup).exists():
            print("  恢复环境变量...")
            self.env_var_manager.restore(Path(env_backup))
        
        # 恢复端口转发
        port_forwards_backup = last_backup.get("port_forwards_backup")
        if port_forwards_backup:
            print("  恢复端口转发...")
            self.port_forward_manager.restore(port_forwards_backup)
        
        # 更新状态
        state["current_profile"] = None
        state["last_backup"] = None
        save_state(state)
        
        print("✓ 已成功回切到上一状态")
        return True

    def show_profile(self, profile_name: str):
        """显示配置档案内容"""
        profile = Profile(profile_name)
        if not profile.file.exists():
            print(f"错误: 配置档案 '{profile_name}' 不存在")
            return
        
        print(f"配置档案: {profile_name}")
        if profile.data.get("description"):
            print(f"描述: {profile.data['description']}")
        print()
        
        # 显示hosts
        hosts = profile.get_hosts()
        print(f"Hosts 配置 ({len(hosts)} 条):")
        for entry in hosts:
            print(f"  {entry['ip']} -> {' '.join(entry['hostnames'])}")
        print()
        
        # 显示环境变量
        env_vars = profile.get_env_vars()
        print(f"环境变量 ({len(env_vars)} 个):")
        for key, value in env_vars.items():
            print(f"  {key} = {value}")
        print()
        
        # 显示端口转发
        port_forwards = profile.get_port_forwards()
        print(f"端口转发 ({len(port_forwards)} 条):")
        for fw in port_forwards:
            proto = fw.get("protocol", "tcp")
            print(f"  {proto} :{fw['from_port']} -> {fw.get('to_ip', '127.0.0.1')}:{fw['to_port']}")

    def create_sample_profiles(self):
        """创建示例配置档案"""
        # 示例1: Web开发环境
        web_profile = Profile("web-dev")
        web_profile.data = {
            "name": "web-dev",
            "description": "Web开发环境配置",
            "hosts": [
                {"ip": "127.0.0.1", "hostnames": ["local.dev", "api.local.dev"]},
                {"ip": "192.168.1.100", "hostnames": ["db.local"]}
            ],
            "env_vars": {
                "NODE_ENV": "development",
                "API_BASE_URL": "http://local.dev:3000",
                "DB_HOST": "db.local",
                "DB_PORT": "5432",
                "DEBUG": "app:*"
            },
            "port_forwards": [
                {"protocol": "tcp", "from_port": 80, "to_ip": "127.0.0.1", "to_port": 3000},
                {"protocol": "tcp", "from_port": 443, "to_ip": "127.0.0.1", "to_port": 3443}
            ]
        }
        web_profile.save()
        
        # 示例2: API测试环境
        api_profile = Profile("api-test")
        api_profile.data = {
            "name": "api-test",
            "description": "API测试环境配置",
            "hosts": [
                {"ip": "127.0.0.1", "hostnames": ["test-api.local"]},
                {"ip": "10.0.0.50", "hostnames": ["redis.test", "mq.test"]}
            ],
            "env_vars": {
                "NODE_ENV": "test",
                "API_BASE_URL": "http://test-api.local:8080",
                "REDIS_HOST": "redis.test",
                "REDIS_PORT": "6379",
                "LOG_LEVEL": "debug"
            },
            "port_forwards": [
                {"protocol": "tcp", "from_port": 8080, "to_ip": "127.0.0.1", "to_port": 5000},
                {"protocol": "tcp", "from_port": 6379, "to_ip": "10.0.0.50", "to_port": 6379}
            ]
        }
        api_profile.save()
        
        # 示例3: 生产环境模拟
        prod_profile = Profile("prod-sim")
        prod_profile.data = {
            "name": "prod-sim",
            "description": "生产环境模拟配置",
            "hosts": [
                {"ip": "127.0.0.1", "hostnames": ["prod-sim.local"]}
            ],
            "env_vars": {
                "NODE_ENV": "production",
                "API_BASE_URL": "https://prod-sim.local",
                "LOG_LEVEL": "error",
                "CACHE_ENABLED": "true"
            },
            "port_forwards": [
                {"protocol": "tcp", "from_port": 80, "to_ip": "127.0.0.1", "to_port": 8080},
                {"protocol": "tcp", "from_port": 443, "to_ip": "127.0.0.1", "to_port": 8443}
            ]
        }
        prod_profile.save()
        
        print("已创建示例配置档案:")
        print("  - web-dev: Web开发环境")
        print("  - api-test: API测试环境")
        print("  - prod-sim: 生产环境模拟")


def main():
    """主函数"""
    init_config_dir()
    
    parser = argparse.ArgumentParser(
        description="环境切换工具 - 管理多个项目的开发环境配置",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例用法:
  env-switcher list              # 列出所有配置档案
  env-switcher show web-dev      # 显示配置档案详情
  env-switcher apply web-dev     # 应用web-dev配置
  env-switcher apply web-dev --force  # 强制应用（覆盖冲突）
  env-switcher rollback          # 回切到上一状态
  env-switcher status            # 显示当前状态
  env-switcher init-samples      # 创建示例配置档案
        """
    )
    
    subparsers = parser.add_subparsers(dest="command", help="可用命令")
    
    # list 命令
    subparsers.add_parser("list", help="列出所有配置档案")
    
    # show 命令
    show_parser = subparsers.add_parser("show", help="显示配置档案详情")
    show_parser.add_argument("profile", help="配置档案名称")
    
    # apply 命令
    apply_parser = subparsers.add_parser("apply", help="应用配置档案")
    apply_parser.add_argument("profile", help="配置档案名称")
    apply_parser.add_argument("--force", "-f", action="store_true", help="强制应用（覆盖冲突配置）")
    
    # rollback 命令
    subparsers.add_parser("rollback", help="回切到上一状态")
    
    # status 命令
    subparsers.add_parser("status", help="显示当前状态")
    
    # init-samples 命令
    subparsers.add_parser("init-samples", help="创建示例配置档案")
    
    args = parser.parse_args()
    
    switcher = Switcher()
    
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
        current = switcher.get_current_profile()
        state = get_state()
        
        print("当前状态:")
        if current:
            print(f"  当前配置档案: {current}")
        else:
            print("  未应用任何配置档案")
        
        if state.get("last_backup"):
            print(f"  最后备份时间: {state['last_backup']['timestamp']}")
        else:
            print("  无可用备份")
        
        # 显示当前配置
        print("\n当前配置:")
        
        # hosts
        hosts_manager = HostsManager()
        hosts_entries = hosts_manager.get_current_entries()
        print(f"  Hosts 条目: {len(hosts_entries)} 条")
        for entry in hosts_entries:
            print(f"    {entry['ip']} -> {' '.join(entry['hostnames'])}")
        
        # 环境变量
        env_manager = EnvVarManager()
        env_vars = env_manager.get_current_variables()
        print(f"  环境变量: {len(env_vars)} 个")
        for key, value in env_vars.items():
            print(f"    {key} = {value}")
        
        # 端口转发
        pf_manager = PortForwardManager()
        forwards = pf_manager.get_current_forwards()
        print(f"  端口转发: {len(forwards)} 条")
        for fw in forwards:
            proto = fw.get("protocol", "tcp")
            print(f"    {proto} :{fw['from_port']} -> {fw['to_ip']}:{fw['to_port']}")
    
    elif args.command == "init-samples":
        switcher.create_sample_profiles()
    
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
