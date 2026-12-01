"""
契约检查模块

在测试运行前验证代码是否满足测试文件的 import 需求
实现"前置契约检查"，实现快速失败（fail-fast）
"""

import ast
import logging
from pathlib import Path
from typing import Dict, List, Optional, Any, Set

logger = logging.getLogger(__name__)


class ContractViolationError(Exception):
    """契约违反错误"""

    def __init__(self, message: str, missing_symbols: List[str] = None):
        super().__init__(message)
        self.missing_symbols = missing_symbols or []


def extract_defined_symbols(content: str, file_path: str = "<unknown>") -> Set[str]:
    """
    从 Python 代码中提取定义的符号（函数、类、模块级变量、重导出符号）

    Args:
        content: Python 源代码
        file_path: 文件路径（用于错误日志）

    Returns:
        定义的符号名称集合
    """
    defined = set()

    try:
        tree = ast.parse(content)
    except SyntaxError as e:
        # 提取语法错误附近的代码片段，帮助定位问题
        error_line = e.lineno or 0
        lines = content.splitlines()
        context_start = max(0, error_line - 3)
        context_end = min(len(lines), error_line + 2)
        context_lines = lines[context_start:context_end]
        
        context_str = "\n".join([
            f"  {context_start + i + 1:4d} | {line}"
            for i, line in enumerate(context_lines)
        ])
        
        logger.error(
            f"【语法错误】{file_path}: {e}\n"
            f"错误位置（第 {error_line} 行附近）:\n{context_str}\n"
            f"提示: 代码存在语法错误，无法提取符号进行契约检查"
        )
        return defined

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # 跳过私有函数（以下划线开头）
            if not node.name.startswith("_"):
                defined.add(node.name)
        elif isinstance(node, ast.ClassDef):
            # 跳过私有类
            if not node.name.startswith("_"):
                defined.add(node.name)
        elif isinstance(node, ast.Assign):
            # 模块级变量赋值（如 router = APIRouter()）
            for target in node.targets:
                if isinstance(target, ast.Name):
                    # 跳过私有变量和单下划线变量
                    # ast.Name 使用 id 属性而非 name
                    if not target.id.startswith("_"):
                        defined.add(target.id)
        # ===== 增加对带类型注解变量的支持 =====
        elif isinstance(node, ast.AnnAssign):
            # 如 calculator_router: APIRouter = APIRouter()
            if isinstance(node.target, ast.Name):
                if not node.target.id.startswith("_"):
                    defined.add(node.target.id)
        # ========== 新增部分：处理重导出 ==========
        elif isinstance(node, ast.ImportFrom):
            # 处理 from X import Y 中的 Y（重导出符号）
            for alias in node.names:
                # 只添加非下划线开头的符号
                if not alias.name.startswith("_"):
                    defined.add(alias.name)
        elif isinstance(node, ast.Import):
            # 处理 import xxx 的情况，将整个模块名加入
            for alias in node.names:
                if not alias.name.startswith("_"):
                    defined.add(alias.name.split('.')[0])  # 只加顶级名
        # =========================================

    return defined


def extract_defined_symbols_with_types(content: str, file_path: str = "<unknown>") -> Dict[str, str]:
    """
    【改进】从 Python 代码中提取定义的符号及其类型
    
    类型包括：
    - "module_level_function": 模块级函数
    - "class": 类定义
    - "static_method": 静态方法（必须通过类名调用）
    - "class_method": 类方法（必须通过类名调用）
    - "instance_method": 实例方法（必须通过实例调用）
    - "variable": 模块级变量
    - "reexport": 重导出的符号

    Args:
        content: Python 源代码
        file_path: 文件路径（用于错误日志）

    Returns:
        符号名称到类型的映射
    """
    symbols = {}
    current_class = None
    
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return symbols
    
    for node in ast.walk(tree):
        # 检测类定义
        if isinstance(node, ast.ClassDef):
            if not node.name.startswith("_"):
                symbols[node.name] = "class"
                current_class = node.name
                
                # 检测类内部的方法
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        method_name = item.name
                        if method_name.startswith("_"):
                            continue
                            
                        # 检测装饰器
                        decorators = [d.id if isinstance(d, ast.Name) else 
                                     d.attr if isinstance(d, ast.Attribute) else ""
                                     for d in item.decorator_list]
                        
                        if "staticmethod" in decorators:
                            symbols[f"{current_class}.{method_name}"] = "static_method"
                        elif "classmethod" in decorators:
                            symbols[f"{current_class}.{method_name}"] = "class_method"
                        else:
                            symbols[f"{current_class}.{method_name}"] = "instance_method"
        
        # 检测模块级函数
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                symbols[node.name] = "module_level_function"
        
        # 检测模块级变量赋值
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    symbols[target.id] = "variable"
        # ===== 增加对带类型注解变量的支持 =====
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and not node.target.id.startswith("_"):
                symbols[node.target.id] = "variable"

        # 检测重导出
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if not alias.name.startswith("_"):
                    symbols[alias.name] = "reexport"
        
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if not alias.name.startswith("_"):
                    top_name = alias.name.split('.')[0]
                    symbols[top_name] = "module"
    
    return symbols


def extract_imported_symbols(content: str) -> Dict[str, Set[str]]:
    """
    从 Python 代码中提取导入的符号

    Args:
        content: Python 源代码

    Returns:
        模块到符号集合的映射，如 {"app.api.v1.health": {"check_status"}}
    """
    imports = {}

    try:
        tree = ast.parse(content)
    except SyntaxError:
        return imports

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module not in imports:
                imports[module] = set()

            for alias in node.names:
                # 跳过通配符导入
                if alias.name != "*":
                    imports[module].add(alias.name)

    return imports


def contract_module_path(module: str) -> str:
    path = module.replace("\\", "/").removesuffix(".py")
    if "/" not in path:
        path = path.replace(".", "/")
    return path.removeprefix("/workspace/").removeprefix("backend/") + ".py"


def verify_contract(
    code_files: Dict[str, str],
    specs: List[Dict[str, Any]]
) -> List[str]:
    """
    验证代码是否满足接口契约

    Args:
        code_files: 文件路径到内容的映射
        specs: 接口规范列表，每项包含 symbol_name, module 等

    Returns:
        缺失的符号列表，如果为空则表示契约满足
    """
    missing = []

    for spec in specs:
        module_path = spec.get("module", "")
        symbol_name = spec.get("symbol_name", "")

        if not module_path or not symbol_name:
            continue

        file_path = contract_module_path(module_path)
        possible_paths = [file_path, f"backend/{file_path}"]

        content = None
        matched_path = None
        for path in possible_paths:
            content = code_files.get(path)
            if content is not None:
                matched_path = path
                break

        if content is None:
            missing.append(f"{symbol_name} in {module_path} (file missing)")
            continue

        # 提取定义的符号（传入文件路径用于错误日志）
        defined_symbols = extract_defined_symbols(content, matched_path or file_path)

        if symbol_name not in defined_symbols:
            missing.append(f"{symbol_name} in {module_path}")

    return missing


def verify_test_imports(
    test_content: str,
    code_files: Dict[str, str],
    interface_specs: List[Dict[str, Any]]
) -> List[str]:
    """
    验证测试文件的导入是否在契约范围内

    Args:
        test_content: 测试文件内容
        code_files: 源代码文件映射
        interface_specs: 接口规范列表

    Returns:
        违规导入的符号列表
    """
    allowed_symbols = {}
    for spec in interface_specs:
        module = spec.get("module")
        if module:
            allowed_symbols.setdefault(contract_module_path(module), set()).add(spec.get("symbol_name", ""))

    # 提取测试文件的导入
    imports = extract_imported_symbols(test_content)

    violations = []

    for module, symbols in imports.items():
        # 只检查从 app 包导入的符号
        if module.startswith("app."):
            for symbol in symbols:
                if symbol not in allowed_symbols.get(contract_module_path(module), set()):
                    violations.append(f"{symbol} from {module}")

    return violations


def verify_test_imports_detailed(
    test_content: str,
    code_files: Dict[str, str],
    interface_specs: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """
    【改进】详细验证测试文件的导入，包括静态方法/类方法的检查
    
    返回详细的错误信息，包括正确的导入方式建议。

    Args:
        test_content: 测试文件内容
        code_files: 源代码文件映射
        interface_specs: 接口规范列表

    Returns:
        违规导入的详细信息列表，每项包含：
        - symbol: 导入的符号名
        - module: 导入的模块
        - error_type: 错误类型 ("not_defined", "static_method", "class_method", "instance_method")
        - message: 错误信息
        - suggestion: 正确的导入/使用方式建议
    """
    violations = []
    
    # 构建允许的符号及其类型映射
    allowed_symbols: Dict[str, str] = {}  # symbol_name -> type
    for spec in interface_specs:
        symbol_name = spec.get("symbol_name", "")
        signature = spec.get("signature", "")
        if symbol_name:
            # 尝试从签名推断类型
            if signature:
                sig_lower = signature.lower()
                if "@staticmethod" in sig_lower:
                    allowed_symbols[symbol_name] = "static_method"
                elif "@classmethod" in sig_lower:
                    allowed_symbols[symbol_name] = "class_method"
                elif "(self" in signature or "( cls" in signature:
                    allowed_symbols[symbol_name] = "instance_method"
                elif signature.startswith("class "):
                    allowed_symbols[symbol_name] = "class"
                else:
                    allowed_symbols[symbol_name] = "module_level_function"
            else:
                allowed_symbols[symbol_name] = "unknown"
    
    # 提取测试文件的导入
    try:
        tree = ast.parse(test_content)
    except SyntaxError:
        return violations
    
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
            
        module = node.module or ""
        if not module.startswith("app."):
            continue
        
        for alias in node.names:
            symbol_name = alias.name
            
            # 检查符号是否在契约中
            if symbol_name not in allowed_symbols:
                # 符号不在契约中，检查是否在源代码中定义为方法
                source_module = module.replace(".", "/") + ".py"
                source_content = code_files.get(source_module) or code_files.get(f"backend/{source_module}")
                
                if source_content:
                    source_symbols = extract_defined_symbols_with_types(source_content)
                    
                    # 检查是否是类的方法
                    for src_symbol, src_type in source_symbols.items():
                        if src_symbol.endswith(f".{symbol_name}"):
                            class_name = src_symbol.split(".")[0]
                            if src_type == "static_method":
                                violations.append({
                                    "symbol": symbol_name,
                                    "module": module,
                                    "error_type": "static_method",
                                    "message": f"'{symbol_name}' 是 {class_name} 的静态方法，不能直接导入",
                                    "suggestion": f"使用 'from {module} import {class_name}'，然后通过 '{class_name}.{symbol_name}(...)' 调用"
                                })
                            elif src_type == "class_method":
                                violations.append({
                                    "symbol": symbol_name,
                                    "module": module,
                                    "error_type": "class_method",
                                    "message": f"'{symbol_name}' 是 {class_name} 的类方法，不能直接导入",
                                    "suggestion": f"使用 'from {module} import {class_name}'，然后通过 '{class_name}.{symbol_name}(...)' 调用"
                                })
                            elif src_type == "instance_method":
                                violations.append({
                                    "symbol": symbol_name,
                                    "module": module,
                                    "error_type": "instance_method",
                                    "message": f"'{symbol_name}' 是 {class_name} 的实例方法，不能直接导入",
                                    "suggestion": f"使用 'from {module} import {class_name}'，实例化后通过 'instance.{symbol_name}(...)' 调用"
                                })
                            break
                    else:
                        # 符号确实不存在
                        violations.append({
                            "symbol": symbol_name,
                            "module": module,
                            "error_type": "not_defined",
                            "message": f"'{symbol_name}' 未在契约中声明，也不在 {module} 中定义",
                            "suggestion": f"检查契约中的 interface_specs，或确认符号名称拼写正确"
                        })
                else:
                    violations.append({
                        "symbol": symbol_name,
                        "module": module,
                        "error_type": "not_defined",
                        "message": f"'{symbol_name}' 未在契约中声明",
                        "suggestion": f"检查契约中的 interface_specs"
                    })
            else:
                # 符号在契约中，检查类型
                symbol_type = allowed_symbols[symbol_name]
                if symbol_type in ["static_method", "class_method", "instance_method"]:
                    # 从 interface_specs 中找到类名
                    class_name = None
                    for spec in interface_specs:
                        if spec.get("symbol_name") == symbol_name:
                            # 尝试从 module 推断类名
                            module_path = spec.get("module", "")
                            if module_path:
                                # 从代码文件中查找包含此方法的类
                                source_module = module_path.replace(".py", "").replace("/", ".")
                                source_file = module_path.replace(".", "/") + ".py"
                                source_content = code_files.get(source_file) or code_files.get(f"backend/{source_file}")
                                if source_content:
                                    source_symbols = extract_defined_symbols_with_types(source_content)
                                    for src_symbol, src_type in source_symbols.items():
                                        if src_type == "class" and f"{src_symbol}.{symbol_name}" in source_symbols:
                                            class_name = src_symbol
                                            break
                            break
                    
                    if class_name:
                        violations.append({
                            "symbol": symbol_name,
                            "module": module,
                            "error_type": symbol_type,
                            "message": f"'{symbol_name}' 是 {class_name} 的{symbol_type.replace('_', '')}，不能直接导入",
                            "suggestion": f"使用 'from {module} import {class_name}'，然后通过 '{class_name}.{symbol_name}(...)' 调用"
                        })
    
    return violations


def _extract_return_keys_from_function(node) -> Set[str]:
    """
    从函数 AST 节点中提取返回字典的键名
    
    Args:
        node: AST FunctionDef 或 AsyncFunctionDef 节点
        
    Returns:
        返回字典的键名集合
    """
    keys = set()
    
    for child in ast.walk(node):
        if isinstance(child, ast.Return) and child.value:
            # 处理 return {"key": value, ...}
            if isinstance(child.value, ast.Dict):
                for key in child.value.keys:
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        keys.add(key.value)
                    elif isinstance(key, ast.Str):  # Python < 3.8
                        keys.add(key.s)
            # 处理 return dict(key=value, ...)
            elif isinstance(child.value, ast.Call):
                if isinstance(child.value.func, ast.Name) and child.value.func.id == 'dict':
                    for keyword in child.value.keywords:
                        keys.add(keyword.arg)
    
    return keys


def verify_return_fields_consistency(
    code_files: Dict[str, str],
    interface_specs: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """
    【跨文件一致性检查】验证代码中的返回字段与契约是否一致
    
    检查函数实际返回的字典键名是否包含契约要求的所有 return_fields。
    
    Args:
        code_files: 代码文件映射 {file_path: content}
        interface_specs: 接口契约列表
        
    Returns:
        不一致的错误列表
    """
    mismatches = []
    
    for spec in interface_specs:
        symbol_name = spec.get("symbol_name", "")
        return_fields = spec.get("return_fields", [])
        
        if not symbol_name or not return_fields:
            continue
        
        # 提取契约要求的键名
        required_keys = set()
        for field in return_fields:
            field_name = field.get("name", "") if isinstance(field, dict) else getattr(field, "name", "")
            if field_name:
                required_keys.add(field_name)
        
        if not required_keys:
            continue
        
        module = spec.get("module")
        if not module:
            continue
        file_path = contract_module_path(module)
        if file_path not in code_files:
            file_path = f"backend/{file_path}"
        content = code_files.get(file_path)
        if content is None:
            continue
        try:
            tree = ast.parse(content)
        except SyntaxError:
            continue

        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name != symbol_name:
                continue
            keys = _extract_return_keys_from_function(node)
            if keys and required_keys - keys:
                mismatches.append({
                    "symbol": symbol_name, "file": file_path,
                    "error": "返回字段与契约不一致", "missing_keys": sorted(required_keys - keys),
                    "required_keys": sorted(required_keys), "actual_keys": sorted(keys - {None}),
                })
            break

    return mismatches


def check_contract_before_test(
    design_output: Dict[str, Any],
    code_files: Dict[str, str],
    test_files: Optional[Dict[str, str]] = None
) -> Dict[str, Any]:
    """
    测试运行前的契约检查（快速失败）

    Args:
        design_output: DesignerAgent 的输出，包含 interface_specs
        code_files: 生成的代码文件映射
        test_files: 生成的测试文件映射（可选）

    Returns:
        检查结果，包含 success 和 violations
    """
    from app.core.code_validator import CodeValidator

    export_errors = CodeValidator.check_required_exports(code_files)
    if export_errors:
        return {"success": False, "violations": export_errors, "type": "missing_public_exports"}

    interface_specs = design_output.get("interface_specs", [])

    if not interface_specs:
        logger.warning("没有接口契约规范，跳过契约检查")
        return {"success": True, "violations": []}

    logger.info(f"开始契约检查，共 {len(interface_specs)} 个接口规范")

    # 1. 检查代码是否实现了所有契约符号
    missing = verify_contract(code_files, interface_specs)

    if missing:
        logger.error(f"契约违反: 缺少 {len(missing)} 个必需符号")
        for m in missing:
            logger.error(f"  - {m}")

        return {
            "success": False,
            "violations": missing,
            "type": "missing_implementation"
        }

    # 2. 【新增】检查返回字段与契约的一致性（跨文件一致性检查）
    return_field_mismatches = verify_return_fields_consistency(code_files, interface_specs)
    if return_field_mismatches:
        logger.error(f"契约违反: 发现 {len(return_field_mismatches)} 个返回字段不一致")
        for mismatch in return_field_mismatches:
            logger.error(
                f"  - {mismatch['symbol']} in {mismatch['file']}: "
                f"缺少键 {mismatch['missing_keys']}"
            )
        
        violations = [
            f"{m['symbol']} in {m['file']}: 缺少返回键 {m['missing_keys']} "
            f"(契约要求: {m['required_keys']}, 实际: {m['actual_keys']})"
            for m in return_field_mismatches
        ]
        
        return {
            "success": False,
            "violations": violations,
            "type": "return_field_mismatch",
            "details": return_field_mismatches
        }

    # 3. 检查测试文件是否只导入了契约内的符号
    if test_files:
        test_violations = []
        for test_path, test_content in test_files.items():
            violations = verify_test_imports(test_content, code_files, interface_specs)
            if violations:
                test_violations.extend([
                    f"{v} (in {test_path})" for v in violations
                ])

        if test_violations:
            logger.error(f"契约违反: 测试文件导入了未定义的符号")
            for v in test_violations:
                logger.error(f"  - {v}")

            return {
                "success": False,
                "violations": test_violations,
                "type": "test_import_violation"
            }

    logger.info("契约检查通过")
    return {"success": True, "violations": []}


# 便捷函数：从文件路径读取内容
def load_code_files(file_paths: List[str], base_path: Optional[Path] = None) -> Dict[str, str]:
    """
    从文件路径列表加载代码内容

    Args:
        file_paths: 文件路径列表
        base_path: 基础路径（可选）

    Returns:
        文件路径到内容的映射
    """
    code_files = {}

    for path in file_paths:
        full_path = Path(path)
        if base_path:
            full_path = base_path / path

        try:
            if full_path.exists():
                content = full_path.read_text(encoding="utf-8")
                code_files[path] = content
        except Exception as e:
            logger.warning(f"无法读取文件 {path}: {e}")

    return code_files


async def check_workspace_contract(
    design_output: Dict[str, Any],
    code: Dict[str, str],
    tests: Dict[str, str],
    file_service,
) -> Dict[str, Any]:
    """Apply the same InterfaceSpec and router gates to pipeline and inline tests."""
    from app.core.contract_validator import ContractValidator
    from app.service.sandbox_workspace import workspace_path

    code = dict(code)
    specs = design_output.get("interface_specs", [])
    for spec in specs:
        module = spec.get("module")
        if module:
            path = workspace_path(contract_module_path(module), backend_relative=True)
            if path not in code:
                read = await file_service.read_file(path)
                if read.exists:
                    code[path] = read.content
    contract = check_contract_before_test(design_output, code, tests)
    if contract["success"] and specs:
        errors = ContractValidator.validate_code_against_contract(
            [{"file_path": path, "content": content} for path, content in code.items()], specs
        )
        main = await file_service.read_file("main.py")
        if main.exists:
            errors.extend(ContractValidator.validate_router_registration(main.content, specs))
        violations = [error for error in errors if not error.startswith("[警告]")]
        contract = {"success": not violations, "violations": violations,
                    "warnings": [error for error in errors if error.startswith("[警告]")]}
    return contract
