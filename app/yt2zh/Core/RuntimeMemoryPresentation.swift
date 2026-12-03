import Foundation

/// An admission estimate is neither measured process memory nor service model
/// residency. A missing/unknown scope must not acquire the new scope's meaning.
enum RuntimeMemoryPresentation {
    static func preflightLines(memoryScope: String?, estimateBasis: String?,
                               clientWorkingSetGB: Double?, estimatedPeakGB: Double?) -> [String] {
        let positivePeak = estimatedPeakGB.flatMap { $0.isFinite && $0 > 0 ? $0 : nil }
        guard memoryScope == "project_owned_inference_only",
              estimateBasis == "inprocess_estimates_http_service_weights_advisory" else {
            if let peak = positivePeak {
                return [String(format: "内存估算 %.1f GB（范围与依据未标注，不代表实际占用）", peak)]
            }
            return ["内存估算范围与依据未标注，不能据此判断实际占用。"]
        }
        var lines = [clientWorkingSetGB == nil
            ? "外部模型内存由服务管理；客户端工作集未测量。"
            : "外部模型内存由服务管理；客户端工作集未标注测量依据。"]
        if let peak = positivePeak {
            lines.append(String(format: "进程内推理预约估算 %.1f GB（不代表实际占用）", peak))
        }
        return lines
    }
}
