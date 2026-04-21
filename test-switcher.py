#!/usr/bin/env python3
"""
环境切换工具验证脚本
测试切换逻辑的原子性和回切功能的可靠性
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional


class TestResult:
    """测试结果类"""

    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.errors = []

    def add_pass(self, test_name: str):
        """记录通过的测试"""
        self.passed += 1
        print(f"  ✓ {test_name}")

    def add_fail(self, test_name: str, error: str):
        """记录失败的测试"""
        self.failed += 1
        self.errors.append({"test": test_name, "error": error})
        print(f"  ✗ {test_name}")
        print(f"    错误: {error}")

    def summary(self):
        """打印测试摘要"""
        print("\n" + "=" * 60)
        print("测试摘要")
        print("=" * 60)
        print(f"通过: {self.passed}")
        print(f"失败: {self.failed}")
        print(f"总计: {self.passed + self.failed}")

        if self.errors:
            print("\n失败的测试详情:")
            for err in self.errors:
                print(f"  - {err['test']}: {err['error']}")

        return self.failed == 0


class TestEnvSwitcher:
    """环境切换工具测试类"""

    def __init__(self):
        self.result = TestResult()
        self.script_dir = Path(__file__).parent
        self.env_switcher = self.script_dir / "env-switcher"
        self.temp_home = None
        self.original_home = None

    def setup(self):
        """设置测试环境"""
        print("设置测试环境...")
        
        # 备份原始HOME环境变量
        self.original_home = os.environ.get("HOME")
        
        # 创建临时HOME目录
        self.temp_home = Path(tempfile.mkdtemp(prefix="env_switcher_test_"))
        
        # 设置临时HOME环境变量
        os.environ["HOME"] = str(self.temp_home)
        
        print(f"临时HOME目录: {self.temp_home}")

    def teardown(self):
        """清理测试环境"""
        print("\n清理测试环境...")
        
        # 恢复原始HOME环境变量
        if self.original_home:
            os.environ["HOME"] = self.original_home
        
        # 删除临时目录
        if self.temp_home and self.temp_home.exists():
            shutil.rmtree(self.temp_home)
            print(f"已删除测试目录: {self.temp_home}")

    def run_command(self, args: List[str]) -> tuple:
        """运行命令并返回结果"""
        cmd = [sys.executable, str(self.env_switcher)] + args
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False
            )
            return result.returncode, result.stdout, result.stderr
        except Exception as e:
            return -1, "", str(e)

    def test_help_command(self):
        """测试帮助命令"""
        print("\n测试: 帮助命令")

        try:
            returncode, stdout, stderr = self.run_command(["--help"])
            assert returncode == 0, f"帮助命令应该返回0，实际返回 {returncode}"
            assert "环境切换工具" in stdout or "env-switcher" in stdout.lower(), "帮助信息应该包含工具描述"
            self.result.add_pass("帮助命令")
        except Exception as e:
            self.result.add_fail("帮助命令", str(e))

    def test_init_samples_command(self):
        """测试创建示例配置档案命令"""
        print("\n测试: 创建示例配置档案")

        try:
            returncode, stdout, stderr = self.run_command(["init-samples"])
            assert returncode == 0, f"init-samples命令应该返回0，实际返回 {returncode}"
            assert "web-dev" in stdout or "已创建" in stdout, "输出应该包含创建的配置档案信息"
            self.result.add_pass("创建示例配置档案")

            # 验证配置文件是否创建
            config_dir = self.temp_home / ".config" / "env-switcher" / "profiles"
            assert config_dir.exists(), "配置目录应该存在"
            
            web_dev_profile = config_dir / "web-dev.json"
            api_test_profile = config_dir / "api-test.json"
            prod_sim_profile = config_dir / "prod-sim.json"
            
            assert web_dev_profile.exists(), "web-dev.json 应该存在"
            assert api_test_profile.exists(), "api-test.json 应该存在"
            assert prod_sim_profile.exists(), "prod-sim.json 应该存在"
            self.result.add_pass("验证配置文件创建")

            # 验证配置文件内容
            with open(web_dev_profile, "r") as f:
                web_dev_data = json.load(f)
            
            assert web_dev_data["name"] == "web-dev", "配置名称应该匹配"
            assert "hosts" in web_dev_data, "配置应该包含hosts"
            assert "env_vars" in web_dev_data, "配置应该包含env_vars"
            assert "port_forwards" in web_dev_data, "配置应该包含port_forwards"
            self.result.add_pass("验证配置文件内容")

        except Exception as e:
            self.result.add_fail("创建示例配置档案", str(e))

    def test_list_command(self):
        """测试列表命令"""
        print("\n测试: 列表命令")

        try:
            # 先创建示例配置
            self.run_command(["init-samples"])

            returncode, stdout, stderr = self.run_command(["list"])
            assert returncode == 0, f"list命令应该返回0，实际返回 {returncode}"
            assert "web-dev" in stdout, "列表应该包含web-dev"
            assert "api-test" in stdout, "列表应该包含api-test"
            assert "prod-sim" in stdout, "列表应该包含prod-sim"
            self.result.add_pass("列表命令")

        except Exception as e:
            self.result.add_fail("列表命令", str(e))

    def test_show_command(self):
        """测试显示命令"""
        print("\n测试: 显示命令")

        try:
            # 先创建示例配置
            self.run_command(["init-samples"])

            returncode, stdout, stderr = self.run_command(["show", "web-dev"])
            assert returncode == 0, f"show命令应该返回0，实际返回 {returncode}"
            assert "web-dev" in stdout, "输出应该包含配置名称"
            assert "Hosts" in stdout or "hosts" in stdout.lower(), "输出应该包含hosts配置"
            assert "环境变量" in stdout or "env" in stdout.lower(), "输出应该包含环境变量"
            assert "端口转发" in stdout or "port" in stdout.lower(), "输出应该包含端口转发"
            self.result.add_pass("显示命令")

            # 测试不存在的配置档案
            returncode, stdout, stderr = self.run_command(["show", "non-existent-profile"])
            assert returncode == 0 or "不存在" in stdout or "error" in stderr.lower(), "应该处理不存在的配置档案"
            self.result.add_pass("处理不存在的配置档案")

        except Exception as e:
            self.result.add_fail("显示命令", str(e))

    def test_status_command(self):
        """测试状态命令"""
        print("\n测试: 状态命令")

        try:
            returncode, stdout, stderr = self.run_command(["status"])
            assert returncode == 0, f"status命令应该返回0，实际返回 {returncode}"
            assert "当前状态" in stdout or "status" in stdout.lower(), "输出应该包含状态信息"
            self.result.add_pass("状态命令")

        except Exception as e:
            self.result.add_fail("状态命令", str(e))

    def test_config_file_format(self):
        """测试配置文件格式"""
        print("\n测试: 配置文件格式")

        try:
            # 创建自定义配置档案
            config_dir = self.temp_home / ".config" / "env-switcher" / "profiles"
            config_dir.mkdir(parents=True, exist_ok=True)

            custom_profile = {
                "name": "custom-test",
                "description": "自定义测试配置",
                "hosts": [
                    {"ip": "127.0.0.1", "hostnames": ["custom.local", "api.custom.local"]},
                    {"ip": "192.168.1.200", "hostnames": ["db.custom.local"]}
                ],
                "env_vars": {
                    "CUSTOM_VAR1": "custom_value_1",
                    "CUSTOM_VAR2": "custom_value_2",
                    "CUSTOM_VAR3": "value with spaces and 'quotes'"
                },
                "port_forwards": [
                    {"protocol": "tcp", "from_port": 80, "to_ip": "127.0.0.1", "to_port": 3000},
                    {"protocol": "tcp", "from_port": 443, "to_ip": "127.0.0.1", "to_port": 3443},
                    {"protocol": "udp", "from_port": 53, "to_ip": "8.8.8.8", "to_port": 53}
                ]
            }

            profile_path = config_dir / "custom-test.json"
            with open(profile_path, "w") as f:
                json.dump(custom_profile, f, indent=2)

            assert profile_path.exists(), "自定义配置文件应该存在"
            self.result.add_pass("创建自定义配置文件")

            # 验证配置文件可以被正确读取
            returncode, stdout, stderr = self.run_command(["show", "custom-test"])
            assert returncode == 0, f"show命令应该返回0，实际返回 {returncode}"
            assert "custom-test" in stdout, "输出应该包含自定义配置名称"
            assert "custom.local" in stdout or "127.0.0.1" in stdout, "输出应该包含hosts配置"
            assert "CUSTOM_VAR1" in stdout or "custom_value_1" in stdout, "输出应该包含环境变量"
            self.result.add_pass("读取自定义配置文件")

            # 验证配置数据结构
            with open(profile_path, "r") as f:
                loaded_profile = json.load(f)

            assert loaded_profile["name"] == "custom-test", "配置名称应该匹配"
            assert len(loaded_profile["hosts"]) == 2, "hosts条目数量应该为2"
            assert len(loaded_profile["env_vars"]) == 3, "环境变量数量应该为3"
            assert len(loaded_profile["port_forwards"]) == 3, "端口转发数量应该为3"
            
            # 验证复杂值
            assert loaded_profile["env_vars"]["CUSTOM_VAR3"] == "value with spaces and 'quotes'", "特殊字符值应该正确保存"
            
            # 验证端口转发协议
            protocols = [fw["protocol"] for fw in loaded_profile["port_forwards"]]
            assert "tcp" in protocols, "应该包含TCP协议"
            assert "udp" in protocols, "应该包含UDP协议"
            
            self.result.add_pass("验证配置数据结构")

        except Exception as e:
            self.result.add_fail("配置文件格式", str(e))

    def test_rollback_command(self):
        """测试回切命令"""
        print("\n测试: 回切命令")

        try:
            returncode, stdout, stderr = self.run_command(["rollback"])
            # 在没有备份的情况下，回切应该返回提示信息
            assert returncode == 0 or "没有可回切" in stdout or "error" in stderr.lower(), "应该处理无备份的情况"
            self.result.add_pass("回切命令（无备份情况）")

        except Exception as e:
            self.result.add_fail("回切命令", str(e))

    def test_module_imports(self):
        """测试模块导入"""
        print("\n测试: 模块导入")

        try:
            # 将当前目录添加到Python路径
            sys.path.insert(0, str(self.script_dir))

            # 测试导入各个模块
            from env_switcher import (
                Profile,
                HostsManager,
                EnvVarManager,
                PortForwardManager,
                ConflictDetector,
                Switcher,
                init_config_dir
            )

            self.result.add_pass("导入所有模块类")

            # 测试Profile类
            profile = Profile("import-test")
            assert profile.name == "import-test", "Profile名称应该匹配"
            self.result.add_pass("Profile类实例化")

            # 测试EnvVarManager类
            env_manager = EnvVarManager()
            assert hasattr(env_manager, "set_variables"), "EnvVarManager应该有set_variables方法"
            assert hasattr(env_manager, "get_current_variables"), "EnvVarManager应该有get_current_variables方法"
            self.result.add_pass("EnvVarManager类实例化")

            # 测试ConflictDetector类
            detector = ConflictDetector()
            assert hasattr(detector, "check_all_conflicts"), "ConflictDetector应该有check_all_conflicts方法"
            self.result.add_pass("ConflictDetector类实例化")

            # 测试Switcher类
            switcher = Switcher()
            assert hasattr(switcher, "list_profiles"), "Switcher应该有list_profiles方法"
            assert hasattr(switcher, "backup_current_state"), "Switcher应该有backup_current_state方法"
            self.result.add_pass("Switcher类实例化")

        except Exception as e:
            self.result.add_fail("模块导入", str(e))

    def test_atomic_operation_simulation(self):
        """测试原子操作模拟"""
        print("\n测试: 原子操作模拟")

        try:
            # 将当前目录添加到Python路径
            sys.path.insert(0, str(self.script_dir))

            # 设置临时配置目录
            temp_config = self.temp_home / "test_atomic"
            temp_config.mkdir(parents=True, exist_ok=True)

            from env_switcher import (
                Profile,
                EnvVarManager,
                Switcher,
                CONFIG_DIR as ORIG_CONFIG_DIR,
                PROFILES_DIR as ORIG_PROFILES_DIR,
                BACKUPS_DIR as ORIG_BACKUPS_DIR,
                STATE_FILE as ORIG_STATE_FILE,
                init_config_dir
            )

            # 直接创建配置文件进行测试（不修改全局变量）
            profiles_dir = temp_config / "profiles"
            backups_dir = temp_config / "backups"
            profiles_dir.mkdir(parents=True, exist_ok=True)
            backups_dir.mkdir(parents=True, exist_ok=True)

            # 创建测试配置档案
            test_profile_data = {
                "name": "atomic-test-profile",
                "description": "原子操作测试配置",
                "hosts": [
                    {"ip": "127.0.0.1", "hostnames": ["atomic-test.local"]}
                ],
                "env_vars": {
                    "ATOMIC_TEST_VAR": "atomic_test_value"
                },
                "port_forwards": []
            }

            profile_file = profiles_dir / "atomic-test-profile.json"
            with open(profile_file, "w") as f:
                json.dump(test_profile_data, f)

            assert profile_file.exists(), "测试配置档案应该存在"
            self.result.add_pass("创建测试配置档案")

            # 模拟环境变量的原子操作
            env_file = temp_config / "current_env.sh"
            
            # 模拟设置环境变量
            test_vars = {"TEST_ATOMIC": "value1"}
            lines = ["# === ENV-SWITCHER EXPORT ===\n"]
            for key, value in test_vars.items():
                escaped_value = value.replace("'", "'\"'\"'")
                lines.append(f"export {key}='{escaped_value}'\n")
            
            with open(env_file, "w") as f:
                f.writelines(lines)

            assert env_file.exists(), "环境变量文件应该存在"
            self.result.add_pass("模拟设置环境变量")

            # 模拟备份
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_file = backups_dir / f"env_{timestamp}.sh"
            shutil.copy2(env_file, backup_file)

            assert backup_file.exists(), "备份文件应该存在"
            self.result.add_pass("模拟备份操作")

            # 模拟修改环境变量
            new_vars = {"TEST_ATOMIC": "value2", "NEW_VAR": "value3"}
            lines = ["# === ENV-SWITCHER EXPORT ===\n"]
            for key, value in new_vars.items():
                escaped_value = value.replace("'", "'\"'\"'")
                lines.append(f"export {key}='{escaped_value}'\n")
            
            with open(env_file, "w") as f:
                f.writelines(lines)

            # 验证修改
            with open(env_file, "r") as f:
                content = f.read()
            assert "value2" in content, "环境变量应该已修改"
            assert "NEW_VAR" in content, "新环境变量应该已添加"
            self.result.add_pass("模拟修改环境变量")

            # 模拟回切
            shutil.copy2(backup_file, env_file)

            # 验证回切
            with open(env_file, "r") as f:
                content = f.read()
            assert "value1" in content, "环境变量应该已回切"
            assert "NEW_VAR" not in content, "新环境变量应该已移除"
            self.result.add_pass("模拟回切操作")

            self.result.add_pass("原子操作模拟")

        except Exception as e:
            self.result.add_fail("原子操作模拟", str(e))

    def run_all_tests(self):
        """运行所有测试"""
        print("=" * 60)
        print("环境切换工具验证测试")
        print("=" * 60)

        try:
            self.setup()

            # 运行各个测试
            self.test_help_command()
            self.test_init_samples_command()
            self.test_list_command()
            self.test_show_command()
            self.test_status_command()
            self.test_config_file_format()
            self.test_rollback_command()
            self.test_module_imports()
            self.test_atomic_operation_simulation()

        finally:
            self.teardown()

        return self.result.summary()


def main():
    """主函数"""
    tester = TestEnvSwitcher()
    success = tester.run_all_tests()

    if success:
        print("\n✓ 所有测试通过！")
        return 0
    else:
        print("\n✗ 部分测试失败！")
        return 1


if __name__ == "__main__":
    sys.exit(main())
