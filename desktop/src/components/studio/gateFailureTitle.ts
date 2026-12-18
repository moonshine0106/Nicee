import type { GateFailureDto } from "../../shared/types";

export function gateFailureTitle(code: GateFailureDto["error_code"]): string {
  switch (code) {
    case "QUALITY_GATE_INFRA_FAILURE":
      return "门禁环境未就绪";
    case "AUTO_GATE_ENV_UNSUPPORTED":
      return "运行环境不支持自动验证（候选已保留）";
    case "AUTO_GATE_NO_TESTS_FOUND":
      return "未发现自动化测试（候选已保留）";
    default:
      return "测试未通过";
  }
}
