//
//  SidecarClient.swift
//  yt2zh
//
//  REST（async/await URLSession）+ SSE 流解析 + 取消。
//  只向本地 sidecar 注入 `X-YT2ZH-Token`。oMLX API Key 由 sidecar 进程环境
//  `OMLX_API_KEY` 与 App 的 OmlxMonitor 各自使用，避免把外部服务凭据重复发送给 sidecar。
//

import Foundation
import CryptoKit

final class SidecarRedirectPolicy: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

struct SidecarClient: Sendable {
    let baseURL: URL
    let token: String
    let connectionID = UUID()
    /// 普通 REST 用 session；SSE 每条流单独建 session 以便精确取消
    private let session: URLSession

    init(baseURL: URL, token: String, session: URLSession? = nil) {
        self.baseURL = baseURL
        self.token = token
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 30
        cfg.waitsForConnectivity = false
        self.session = session ?? URLSession(configuration: cfg, delegate: SidecarRedirectPolicy(), delegateQueue: nil)
    }

    // MARK: - 请求构造

    private func makeRequest(path: String, method: String = "GET") -> URLRequest {
        makeRequest(url: baseURL.appendingPathComponent(path), method: method)
    }

    private func makeRequest(url: URL, method: String) -> URLRequest {
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.setValue(token, forHTTPHeaderField: "X-YT2ZH-Token")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        return request
    }

    private func responseData(for request: URLRequest) async throws -> (Data, URLResponse) {
        try Task.checkCancellation()
        do {
            let response = try await session.data(for: request)
            try Task.checkCancellation()
            return response
        } catch {
            if RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) {
                throw CancellationError()
            }
            throw SidecarError.underlying(error.localizedDescription)
        }
    }

    /// 统一响应校验：非 2xx 时尝试按契约解析 {"error": {...}}，否则返回原始 body 摘要
    private func validate(_ data: Data, _ response: URLResponse) throws {
        guard let http = response as? HTTPURLResponse else {
            throw SidecarError.underlying("非 HTTP 响应")
        }
        guard (200..<300).contains(http.statusCode) else {
            if (300..<400).contains(http.statusCode) { throw SidecarError.underlying("服务重定向已拒绝。") }
            if let envelope = try? JSONDecoder().decode(APIErrorEnvelope.self, from: data) {
                throw SidecarError.api(
                    statusCode: http.statusCode,
                    code: envelope.error.code,
                    message: envelope.error.message,
                    stage: envelope.error.stage)
            }
            let body = String(data: data, encoding: .utf8) ?? "<binary>"
            throw SidecarError.http(statusCode: http.statusCode, body: body)
        }
    }

    private func send<Req: Encodable, Res: Decodable>(
        path: String, method: String, body: Req?, decode: Res.Type, timeout: TimeInterval? = nil
    ) async throws -> Res {
        var request = makeRequest(path: path, method: method)
        if let timeout { request.timeoutInterval = timeout }
        if let body {
            request.httpBody = try JSONEncoder().encode(body)
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        do {
            return try JSONDecoder().decode(Res.self, from: data)
        } catch {
            throw SidecarError.underlying("响应解码失败: \(error.localizedDescription)")
        }
    }

    private func sendNoBody<Res: Decodable>(path: String, method: String, decode: Res.Type) async throws -> Res {
        let request = makeRequest(path: path, method: method)
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        do {
            return try JSONDecoder().decode(Res.self, from: data)
        } catch {
            throw SidecarError.underlying("响应解码失败: \(error.localizedDescription)")
        }
    }

    // MARK: - REST 端点（API_CONTRACT §2）

    func environmentReport() async throws -> EnvironmentReport {
        try await sendNoBody(path: "environment", method: "GET", decode: EnvironmentReport.self)
    }

    func glossaryLibrary() async throws -> GlossaryLibrary {
        let value = try await sendNoBody(path: "glossary", method: "GET", decode: GlossaryLibrary.self)
        guard value.isSupported else { throw SidecarError.underlying("术语库响应无效。") }
        return value
    }

    func saveGlossaryLibrary(_ request: GlossarySaveRequest) async throws -> GlossaryLibrary {
        let value = try await send(path: "glossary", method: "PUT", body: request, decode: GlossaryLibrary.self)
        guard value.isSupported else { throw SidecarError.underlying("术语库保存响应无效。") }
        return value
    }

    func taskGlossary(id: String) async throws -> TaskGlossary {
        let value = try await sendNoBody(path: "jobs/\(id)/glossary", method: "GET", decode: TaskGlossary.self)
        guard value.isSupported, value.jobID == id else { throw SidecarError.underlying("术语设置与任务不一致。") }
        return value
    }

    func saveTaskGlossary(id: String, request: TaskGlossarySaveRequest) async throws -> TaskGlossary {
        let value = try await send(path: "jobs/\(id)/glossary", method: "PUT", body: request, decode: TaskGlossary.self)
        guard value.isSupported, value.jobID == id else { throw SidecarError.underlying("术语保存响应与任务不一致。") }
        return value
    }

    /// Read-only local media discovery; job creation remains a separate request.
    func inspectMedia(source: String, output: OutputFormat) async throws -> MediaInspectionReport {
        try await send(path: "media/inspect", method: "POST",
                       body: MediaInspectionRequest(source: source, output: output.rawValue),
                       decode: MediaInspectionReport.self)
    }

    func inspectReference(source: String, startFrame: Int? = nil, endFrame: Int? = nil) async throws -> VoiceReferenceInspection {
        guard TaskReferenceSettings.validPath(source), VoiceReferenceRangePolicy.validOptionalFrames(start: startFrame, end: endFrame) else {
            throw SidecarError.underlying("参考音频或选段无效。")
        }
        let report = try await send(path: "media/reference-inspect", method: "POST",
                       body: VoiceReferenceRequest(source: source, startFrame: startFrame, endFrame: endFrame), decode: VoiceReferenceInspection.self)
        guard report.isSupported,
              startFrame.map({ $0 == report.selection.startFrame }) ?? (report.selection.startFrame == 0),
              endFrame.map({ $0 == report.selection.endFrame }) ?? true else {
            throw SidecarError.underlying("参考音频检查与当前选段不一致。")
        }
        return report
    }
    func referenceSettings(id: String) async throws -> TaskReferenceSettings {
        let value = try await sendNoBody(path: "jobs/\(id)/reference-settings", method: "GET", decode: TaskReferenceSettings.self)
        guard value.isSupported, value.jobID == id else { throw SidecarError.underlying("参考设置响应与任务不一致。") }
        return value
    }
    func saveReferenceSettings(id: String, request: ReferenceSettingsSaveRequest) async throws -> TaskReferenceSettings {
        guard request.isSupported else { throw SidecarError.underlying("参考选段或保存版本无效，请重新检查。") }
        let value = try await send(path: "jobs/\(id)/reference-settings", method: "PUT", body: request, decode: TaskReferenceSettings.self)
        guard value.isSupported, value.jobID == id else { throw SidecarError.underlying("保存响应与任务不一致，请重新载入核对。") }
        return value
    }
    func previewReferenceProcessing(id: String, request: ReferenceProcessingRequest) async throws -> ReferenceProcessingPreview {
        guard request.isSupported, request.previewToken == nil else { throw SidecarError.underlying("参考处理参数无效。") }
        let value = try await send(path: "jobs/\(id)/reference-processing/preview", method: "POST", body: request, decode: ReferenceProcessingPreview.self)
        guard value.matches(jobID: id, request: request), value.original.decodedWAV() != nil, value.processed.decodedWAV() != nil else {
            throw SidecarError.underlying("参考处理预览与任务、选段或参数不一致。")
        }
        return value
    }
    func saveReferenceProcessing(id: String, request: ReferenceProcessingRequest) async throws -> TaskReferenceSettings {
        guard request.isSupported, request.previewToken != nil else { throw SidecarError.underlying("请先生成并核对处理预览。") }
        let value = try await send(path: "jobs/\(id)/reference-processing", method: "POST", body: request, decode: TaskReferenceSettings.self)
        guard value.isSupported, value.jobID == id, let processing = value.processing, processing.recipe == request.recipe,
              processing.text.map({ Array($0.utf8) }) == request.reference.text.map({ Array($0.utf8) }) else { throw SidecarError.underlying("参考处理保存响应无效，请只读刷新核对。") }
        return value
    }
    func undoReferenceProcessing(id: String, expectedToken: String) async throws -> TaskReferenceSettings {
        guard ReviewDocument.validToken(expectedToken) else { throw SidecarError.underlying("参考设置版本无效。") }
        let value = try await send(path: "jobs/\(id)/reference-processing/undo", method: "POST", body: ReferenceProcessingUndoRequest(expectedToken: expectedToken), decode: TaskReferenceSettings.self)
        guard value.isSupported, value.jobID == id, value.processing == nil else { throw SidecarError.underlying("还原参考响应无效，请只读刷新核对。") }
        return value
    }

    /// Reads and hashes existing local model files. It does not start the worker.
    func inspectAlignment(modelPath: String? = nil) async throws -> ManagedAlignmentInspection {
        var request = makeRequest(path: "alignment/inspect", method: "POST")
        request.timeoutInterval = 300
        request.httpBody = try JSONEncoder().encode(ManagedAlignmentInspectionRequest(modelPath: modelPath))
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        let report: ManagedAlignmentInspection
        do { report = try JSONDecoder().decode(ManagedAlignmentInspection.self, from: data) }
        catch { throw SidecarError.underlying("对齐模型检查响应无效。") }
        guard !report.available || report.usable else {
            throw SidecarError.underlying("对齐模型检查未返回完整有效的目录和校验值。")
        }
        return report
    }

    /// Read-only local model discovery. It never starts an audio worker.
    func inspectAudio(role: InferenceRole, modelPath: String? = nil) async throws -> ManagedAudioInspection {
        guard ManagedAudioConfiguration.supports(role) else {
            throw SidecarError.underlying("只有语音识别与配音可以检查本机音频模型。")
        }
        return try await inspectModel(role: role, modelPath: modelPath)
    }

    func localModelCandidates(for role: InferenceRole) async throws -> [LocalModelCandidate] {
        try await sendNoBody(path: "runtime/model-candidates/\(role.rawValue)", method: "GET", decode: [LocalModelCandidate].self)
    }

    func inspectModel(role: InferenceRole, modelPath: String? = nil) async throws -> ManagedAudioInspection {
        let path = ManagedAudioConfiguration.supports(role) ? "audio/inspect" : "text/inspect"
        var request = makeRequest(path: path, method: "POST")
        request.timeoutInterval = 300
        request.httpBody = try JSONEncoder().encode(ManagedAudioInspectionRequest(role: role, modelPath: modelPath))
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        let report: ManagedAudioInspection
        do { report = try JSONDecoder().decode(ManagedAudioInspection.self, from: data) }
        catch { throw SidecarError.underlying("本机模型检查响应无效。") }
        guard report.role == role, !report.available || report.usable else {
            throw SidecarError.underlying("模型检查未返回匹配能力的有效目录、校验值与能力声明。")
        }
        return report
    }

    func voiceReference(id: String) async throws -> TaskVoiceReference {
        try await sendNoBody(path: "jobs/\(id)/reference", method: "GET", decode: TaskVoiceReference.self)
    }

    func transcriptionDiagnostic(id: String) async throws -> TranscriptionDiagnostic {
        let report: TranscriptionDiagnostic = try await sendNoBody(
            path: "jobs/\(id)/transcription-diagnostic", method: "GET", decode: TranscriptionDiagnostic.self)
        guard report.isSupported else { throw SidecarError.underlying("转写诊断内容无效，请刷新后重试。") }
        return report
    }

    func confirmSourceAudioTail(id: String, diagnosticToken: String) async throws -> JobStatus {
        guard TranscriptionDiagnostic.validDigest(diagnosticToken) else {
            throw SidecarError.underlying("转写诊断已失效，请重新检查。")
        }
        return try await send(path: "jobs/\(id)/source-audio-tail", method: "POST",
            body: SourceAudioTailConfirmation(diagnosticToken: diagnosticToken), decode: JobStatus.self)
    }

    /// GET /health
    func health() async throws -> HealthResponse {
        try await sendNoBody(path: "health", method: "GET", decode: HealthResponse.self)
    }

    // V6: structured maintenance requests; callers cannot choose removal paths.
    func storagePlan(id: String) async throws -> StoragePlan {
        try await sendNoBody(path: "jobs/\(id)/storage", method: "GET", decode: StoragePlan.self)
    }
    func sourceLibrary() async throws -> SourceLibraryOverview {
        let value = try await sendNoBody(path: "storage/sources", method: "GET", decode: SourceLibraryOverview.self)
        guard value.isSupported else { throw SidecarError.underlying("素材总览内容无效，请重新检查。") }
        return value
    }
    func storageRecovery() async throws -> StorageRecoveryCatalog {
        let value = try await sendNoBody(path: "storage/recovery", method: "GET", decode: StorageRecoveryCatalog.self)
        guard value.isSupported else { throw SidecarError.underlying("回收记录内容无效，原文件保持保留。") }
        return value
    }
    func storageRecoveryRecord(id: String) async throws -> StorageRecoveryRecord {
        guard StorageLibraryPolicy.isSHA(id) else { throw SidecarError.underlying("回收记录标识无效。") }
        let value = try await sendNoBody(path: "storage/recovery/\(id)", method: "GET", decode: StorageRecoveryRecord.self)
        guard value.isSupported, value.recoveryID == id else { throw SidecarError.underlying("回收记录与请求不符，请重新检查。") }
        return value
    }
    func restoreStorageRecord(id: String, jobID: String, expectedToken: String) async throws -> StorageRestoreReceipt {
        guard StorageLibraryPolicy.isSHA(id), StorageLibraryPolicy.isJobID(jobID), StorageLibraryPolicy.isSHA(expectedToken) else {
            throw SidecarError.underlying("恢复请求的记录或确认凭据无效，请重新检查。")
        }
        let value = try await send(path: "storage/recovery/\(id)/restore", method: "POST",
            body: StorageRestoreRequest(expectedToken: expectedToken), decode: StorageRestoreReceipt.self)
        guard value.matches(recoveryID: id, jobID: jobID, requestToken: expectedToken) else {
            throw SidecarError.underlying("恢复回执与请求不符，请只读检查恢复结果。")
        }
        return value
    }
    func cleanupStorage(id: String, planToken: String) async throws -> StorageCleanupResult {
        try await send(path: "jobs/\(id)/storage/cleanup", method: "POST",
            body: StorageCleanupRequest(planToken: planToken), decode: StorageCleanupResult.self)
    }
    func deleteJobRecord(id: String, keepFiles: Bool) async throws -> StorageDeleteResult {
        try await send(path: "jobs/\(id)/storage/delete-record", method: "POST",
            body: StorageDeleteRequest(keepFiles: keepFiles), decode: StorageDeleteResult.self)
    }
    func acquireStorageLease(id: String) async throws -> StorageReadLease {
        try await send(path: "jobs/\(id)/storage/lease", method: "POST",
            body: EmptyBody(), decode: StorageReadLease.self)
    }
    func releaseStorageLease(id: String, leaseID: String) async throws {
        let _: OkResponse = try await sendNoBody(path: "jobs/\(id)/storage/lease/\(leaseID)",
            method: "DELETE", decode: OkResponse.self)
    }

    /// Atomic manifest + lease acquisition. A stable request ID makes a lost
    /// response recoverable without acquiring an untracked second lease.
    func openMedia(id: String, requestID: UUID) async throws -> MediaManifest {
        var request = makeRequest(path: "jobs/\(id)/media/open", method: "POST")
        request.httpBody = try JSONEncoder().encode(MediaOpenRequest(requestID: requestID.uuidString.lowercased()))
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        let raw = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        let leaseID = raw?["lease_id"] as? String
        do {
            let manifest = try JSONDecoder().decode(MediaManifest.self, from: data)
            guard manifest.isSupported, let leaseID = manifest.leaseID, MediaManifest.validLeaseID(leaseID) else {
                throw SidecarError.underlying("媒体清单或读取凭据无效。")
            }
            return manifest
        } catch {
            // Even a malformed manifest can carry a real lease. Release it
            // before reporting protocol failure; never hand paths to AVPlayer.
            if let leaseID, MediaManifest.validLeaseID(leaseID) {
                try await releaseMedia(id: id, leaseID: leaseID)
            }
            throw error
        }
    }
    func closeMediaSession(id: String, requestID: UUID) async throws {
        let _: OkResponse = try await sendNoBody(path: "jobs/\(id)/media/session/\(requestID.uuidString.lowercased())", method: "DELETE", decode: OkResponse.self)
    }
    func releaseMedia(id: String, leaseID: String) async throws {
        guard MediaManifest.validLeaseID(leaseID) else { throw SidecarError.underlying("无效的媒体读取凭据。") }
        let _: OkResponse = try await sendNoBody(path: "jobs/\(id)/media/lease/\(leaseID)", method: "DELETE", decode: OkResponse.self)
    }

    /// GET /models
    func models() async throws -> ModelsResponse {
        try await sendNoBody(path: "models", method: "GET", decode: ModelsResponse.self)
    }

    /// POST /jobs  {"url": "...", "options": JobOptions} → JobStatus
    func createJob(url: String, options: JobOptions) async throws -> JobStatus {
        try await send(path: "jobs", method: "POST",
                       body: CreateJobRequest(url: url, options: options),
                       decode: JobStatus.self)
    }

    /// GET /jobs → [JobStatus]
    func fillSourcePreview(id: String) async throws -> JobSourcePreview {
        struct Receipt: Decodable {
            let jobID: String
            let preview: JobSourcePreview
            enum CodingKeys: String, CodingKey { case jobID = "job_id", preview = "source_preview" }
        }
        guard StorageLibraryPolicy.isJobID(id) else { throw SidecarError.underlying("任务标识无效") }
        let receipt = try await sendNoBody(path: "jobs/\(id)/source-preview/fill", method: "POST", decode: Receipt.self)
        guard receipt.jobID == id, let title = receipt.preview.title, !title.isEmpty, title.count <= 500,
              receipt.preview.coverSHA256.map(StorageLibraryPolicy.isSHA) != false else {
            throw SidecarError.underlying("视频信息与所选任务不一致")
        }
        return receipt.preview
    }

    func jobCover(id: String, digest: String) async throws -> Data {
        guard StorageLibraryPolicy.isJobID(id), StorageLibraryPolicy.isSHA(digest) else {
            throw SidecarError.underlying("封面标识无效")
        }
        var request = makeRequest(path: "jobs/\(id)/cover/\(digest)")
        request.setValue("image/jpeg", forHTTPHeaderField: "Accept")
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        guard response.mimeType == "image/jpeg", data.count <= 24 * 1024,
              SHA256.hash(data: data).map({ String(format: "%02x", $0) }).joined() == digest else {
            throw SidecarError.underlying("封面格式无效")
        }
        return data
    }

    func listJobs() async throws -> [JobStatus] {
        try await sendNoBody(path: "jobs", method: "GET", decode: [JobStatus].self)
    }

    /// GET /jobs/{id} → JobStatus
    func job(id: String) async throws -> JobStatus {
        try await sendNoBody(path: "jobs/\(id)", method: "GET", decode: JobStatus.self)
    }

    /// POST /jobs/{id}/cancel → JobStatus
    func cancelJob(id: String) async throws -> JobStatus {
        // 契约无请求体；显式发送空 JSON 对象以兼容严格校验的服务端
        try await send(path: "jobs/\(id)/cancel", method: "POST",
                       body: EmptyBody(), decode: JobStatus.self)
    }

    /// POST /jobs/{id}/rerun  {"from_stage": "translate"} → JobStatus
    func rerunJob(id: String, fromStage: Stage, retryUnknown: Bool = false) async throws -> JobStatus {
        try await send(path: "jobs/\(id)/rerun", method: "POST",
                       body: RerunRequest(fromStage: fromStage, retryUnknown: retryUnknown), decode: JobStatus.self)
    }

    /// GET /jobs/{id}/artifacts/translate → TranslationArtifact（03/04 JSON 取中间产物）
    func translationArtifact(id: String) async throws -> TranslationArtifact {
        let request = makeRequest(path: "jobs/\(id)/artifacts/translate", method: "GET")
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        do {
            return try JSONDecoder().decode(TranslationArtifact.self, from: data)
        } catch {
            throw SidecarError.underlying("译文产物解码失败: \(error.localizedDescription)")
        }
    }

    /// GET /jobs/{id}/artifacts/{stage} → 原始字节（字幕/音频等二进制产物下载）
    func artifactData(id: String, stage: Stage) async throws -> Data {
        let request = makeRequest(path: "jobs/\(id)/artifacts/\(stage.rawValue)", method: "GET")
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        return data
    }

    /// PUT /jobs/{id}/artifacts/translate  {"segments": [Segment]} → {"ok": true}
    @discardableResult
    func saveTranslation(id: String, segments: [Segment]) async throws -> OkResponse {
        var request = makeRequest(path: "jobs/\(id)/artifacts/translate", method: "PUT")
        request.httpBody = try JSONEncoder().encode(SaveTranslationRequest(segments: segments))
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        do {
            return try JSONDecoder().decode(OkResponse.self, from: data)
        } catch {
            throw SidecarError.underlying("响应解码失败: \(error.localizedDescription)")
        }
    }

    // MARK: - Runtime / Scheduler（API_CONTRACT_V3）

    /// GET /runtime/status → 资源槽占用与等待数
    func runtimeStatus() async throws -> RuntimeStatusResponse {
        try await sendNoBody(path: "runtime/status", method: "GET", decode: RuntimeStatusResponse.self)
    }

    /// POST /runtime/preflight → 在真正创建任务前检查 oMLX 模型可用性
    func runtimePreflight(options: JobOptions) async throws -> RuntimePreflightResponse {
        try await send(path: "runtime/preflight", method: "POST",
                       body: RuntimePreflightRequest(options: options),
                       decode: RuntimePreflightResponse.self)
    }

    func runtimeCapabilities(options: JobOptions) async throws -> RuntimeCapabilities {
        try await send(path: "runtime/capabilities", method: "POST",
                       body: RuntimePreflightRequest(options: options), decode: RuntimeCapabilities.self)
    }

    // V7: revision-aware editing. Old blind PUT is not used by the workspace.
    func reviewDocument(id: String) async throws -> ReviewDocument {
        try await sendNoBody(path: "jobs/\(id)/review", method: "GET", decode: ReviewDocument.self)
    }
    func saveReview(id: String, request: ReviewSaveRequest) async throws -> ReviewDocument {
        try await send(path: "jobs/\(id)/review", method: "PUT", body: request, decode: ReviewDocument.self)
    }
    func suggestDuration(id: String, request: ReviewDurationRequest) async throws -> ReviewDurationSuggestions {
        guard ReviewDocument.validToken(request.baseRevision), (1...20).contains(request.segmentIDs.count),
              request.segmentIDs.allSatisfy({ $0 > 0 }), Set(request.segmentIDs).count == request.segmentIDs.count else {
            throw ReviewEditingError.unsupportedDocument
        }
        let result = try await send(path: "jobs/\(id)/review/duration-suggestions", method: "POST",
            body: request, decode: ReviewDurationSuggestions.self, timeout: 300)
        guard result.matches(request) else { throw ReviewEditingError.unsupportedDocument }
        return result
    }
    func sourceReview(id: String) async throws -> SourceReviewDocument {
        let value = try await sendNoBody(path: "jobs/\(id)/source-review", method: "GET", decode: SourceReviewDocument.self)
        guard value.isSupported else { throw ReviewEditingError.unsupportedDocument }
        return value
    }
    func saveSourceReview(id: String, request: SourceReviewSaveRequest) async throws -> SourceReviewDocument {
        guard ReviewDocument.validToken(request.baseRevision),
              request.baseTranslationRevision.map(ReviewDocument.validToken) ?? true,
              !request.edits.isEmpty, request.edits.count <= 50_000,
              request.edits.allSatisfy({ SourceReviewSegment.validText($0.text) }),
              Set(request.edits.map(\.id)).count == request.edits.count,
              request.edits.allSatisfy({ $0.id > 0 && $0.id <= 2_147_483_647 }) else {
            throw ReviewEditingError.unsupportedDocument
        }
        let value = try await send(path: "jobs/\(id)/source-review", method: "PUT", body: request, decode: SourceReviewDocument.self)
        guard value.isSupported else { throw ReviewEditingError.unsupportedDocument }
        return value
    }
    func saveSourceStructure(id: String, request: SourceStructureSaveRequest) async throws -> SourceReviewDocument {
        guard ReviewDocument.validToken(request.baseRevision), request.baseTranslationRevision.map(ReviewDocument.validToken) ?? true,
              request.baseMaxSegmentID > 0, request.baseMaxSegmentID <= 2_147_483_647,
              !request.operations.isEmpty, request.operations.count <= 1000,
              request.operations.allSatisfy(\.isSyntacticallyValid) else { throw ReviewEditingError.unsupportedDocument }
        let value = try await send(path: "jobs/\(id)/source-review/structure", method: "POST", body: request, decode: SourceReviewDocument.self)
        guard value.isSupported else { throw ReviewEditingError.unsupportedDocument }
        return value
    }
    func retranslateSource(id: String, request: SourceReviewBase) async throws -> JobStatus {
        guard ReviewDocument.validToken(request.baseRevision), request.baseTranslationRevision.map(ReviewDocument.validToken) ?? true else {
            throw ReviewEditingError.unsupportedDocument
        }
        return try await send(path: "jobs/\(id)/source-review/retranslate", method: "POST", body: request, decode: JobStatus.self)
    }
    func reviewCheckpoint(id: String) async throws -> ReviewCheckpointStatus {
        let value = try await sendNoBody(path: "jobs/\(id)/review-checkpoint", method: "GET", decode: ReviewCheckpointStatus.self)
        guard value.isSupported else { throw SidecarError.underlying("配音前校对状态无效，请重新读取任务。") }
        return value
    }
    func sourceReviewCheckpoint(id: String) async throws -> SourceReviewCheckpointStatus {
        let value = try await sendNoBody(path: "jobs/\(id)/source-review-checkpoint", method: "GET", decode: SourceReviewCheckpointStatus.self)
        guard value.isSupported else { throw SidecarError.underlying("翻译前原文校对状态无效，请重新读取任务。") }
        return value
    }
    func confirmSourceReviewCheckpoint(id: String, baseToken: String) async throws -> JobStatus {
        guard ReviewDocument.validToken(baseToken) else { throw SidecarError.underlying("原文确认依据无效，请重新载入后确认。") }
        return try await send(path: "jobs/\(id)/source-review-checkpoint", method: "POST",
            body: SourceReviewCheckpointConfirmation(baseToken: baseToken), decode: JobStatus.self)
    }
    func confirmReviewCheckpoint(id: String, baseRevision: String) async throws -> JobStatus {
        guard ReviewDocument.validToken(baseRevision) else {
            throw SidecarError.underlying("已保存译文修订无效，请重新载入后确认。")
        }
        return try await send(path: "jobs/\(id)/review-checkpoint", method: "POST",
                              body: ReviewCheckpointConfirmation(baseRevision: baseRevision), decode: JobStatus.self)
    }
    func outputQuality(id: String) async throws -> OutputQualityReport {
        try await sendNoBody(path: "jobs/\(id)/quality", method: "GET", decode: OutputQualityReport.self)
    }
    func acquireReviewExportLease(id: String, document: ReviewDocument,
                                  quality: OutputQualityReport, acknowledgementToken: String?, destination: URL) async throws -> StorageReadLease {
        guard destination.isFileURL else { throw SidecarError.underlying("导出目标必须是本地文件。") }
        guard quality.permitsExport(revision: document.revision, acknowledgementToken: acknowledgementToken) else {
            throw SidecarError.underlying("质量报告未通过，或尚未确认当前警告。")
        }
        guard document.canExportLatest, let token = document.result.token else {
            throw SidecarError.underlying("结果未验证或不对应当前译文，请重新生成。")
        }
        return try await send(path: "jobs/\(id)/review/export-lease", method: "POST",
                              body: ReviewExportRequest(revision: document.revision, resultToken: token,
                                qualityToken: quality.reportToken, acknowledgeWarnings: quality.requiresAcknowledgement,
                                destination: destination.path), decode: StorageReadLease.self)
    }

    func jobOutputs(id: String) async throws -> JobOutputs {
        try await sendNoBody(path: "jobs/\(id)/artifacts/mux", method: "GET", decode: JobOutputs.self)
    }

    func jobMetrics(id: String) async throws -> JobMetrics {
        try await sendNoBody(path: "jobs/\(id)/metrics", method: "GET", decode: JobMetrics.self)
    }

    /// Local download only. Never uploads the archive to any service.
    func diagnostics(id: String? = nil) async throws -> Data {
        let path = id.map { "jobs/\($0)/diagnostics" } ?? "runtime/diagnostics"
        let (data, response) = try await responseData(for: makeRequest(path: path, method: "GET"))
        try validate(data, response)
        return data
    }

    // MARK: - 引擎管理（API_CONTRACT_V2 §2）

    /// GET /engine/status → EngineStatus（yt-dlp/ffmpeg 版本、managed、更新检查信息）
    func engineStatus() async throws -> EngineStatus {
        try await sendNoBody(path: "engine/status", method: "GET", decode: EngineStatus.self)
    }

    /// POST /engine/update → {"ok","from","to"}。
    /// 409 冲突（ENGINE_UNMANAGED / ENGINE_UPDATE_BUSY）由 validate() 统一
    /// 解析为 SidecarError.api(statusCode: 409, code: ...)，调用方按 code 引导。
    func triggerEngineUpdate() async throws -> EngineUpdateResult {
        // 契约无请求体；显式发送空 JSON 对象以兼容严格校验的服务端
        try await send(path: "engine/update", method: "POST",
                       body: EmptyBody(), decode: EngineUpdateResult.self)
    }

    /// GET /jobs/{id}/logs?tail=N → 落盘历史日志行（tail 默认 200，契约上限 2000）
    func jobLogs(jobID: String, tail: Int = 200) async throws -> [String] {
        let clamped = max(1, min(tail, 2000))
        // 带 query 的 URL 不能走 appendingPathComponent（"?" 会被转义为 %3F），
        // 用 URLComponents 显式拼接 queryItems
        var components = URLComponents(
            url: baseURL.appendingPathComponent("jobs/\(jobID)/logs"),
            resolvingAgainstBaseURL: false)
        components?.queryItems = [URLQueryItem(name: "tail", value: String(clamped))]
        guard let url = components?.url else {
            throw SidecarError.underlying("无法构造日志请求 URL")
        }
        let request = makeRequest(url: url, method: "GET")
        let (data, response) = try await responseData(for: request)
        try validate(data, response)
        do {
            return try JSONDecoder().decode(JobLogsResponse.self, from: data).lines
        } catch {
            throw SidecarError.underlying("响应解码失败: \(error.localizedDescription)")
        }
    }

    // MARK: - SSE 流（GET /jobs/{id}/events）

    /// 订阅任务事件流（GET /jobs/{id}/events）。返回 AsyncThrowingStream：
    /// - 逐行解析 SSE：支持多行 `data:`（以 "\n" 连接）、`:` 注释行、心跳；
    /// - 断线（流结束或抛错）由调用方（JobViewModel）负责重连并先 GET /jobs/{id} 恢复状态；
    /// - 取消：stream 终止时自动 cancel 消费 task 并 invalidate 专属 session，立即断开连接。
    func events(jobID: String) -> AsyncThrowingStream<JobEvent, Error> {
        openEventStream(path: "jobs/\(jobID)/events")
    }

    /// 订阅引擎事件流（GET /engine/events，API_CONTRACT_V2 §2）：
    /// 引擎更新进度（复用 progress/log 形态）与终态（{"type":"engine",...}）事件；
    /// 终态下发后服务端收流。解析/取消策略与任务事件流完全一致。
    func engineEvents() -> AsyncThrowingStream<JobEvent, Error> {
        openEventStream(path: "engine/events")
    }

    /// SSE 流公共实现（任务/引擎事件流共享同一解析与取消策略）
    private func openEventStream(path: String) -> AsyncThrowingStream<JobEvent, Error> {
        AsyncThrowingStream(bufferingPolicy: .bufferingNewest(1000)) { continuation in
            // 每条 SSE 流独立 session：取消时 invalidateAndCancel 不影响其它请求
            let cfg = URLSessionConfiguration.ephemeral
            // 15s heartbeat; reconnect after 45s without bytes, including sleep/wake.
            // Resource timeout limits total lifetime; request timeout is inactivity.
            cfg.timeoutIntervalForRequest = 45
            cfg.timeoutIntervalForResource = 7 * 24 * 3600
            let sseSession = URLSession(configuration: cfg, delegate: SidecarRedirectPolicy(), delegateQueue: nil)

            var request = URLRequest(url: baseURL.appendingPathComponent(path))
            request.setValue(token, forHTTPHeaderField: "X-YT2ZH-Token")
            request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
            request.setValue("no-cache", forHTTPHeaderField: "Cache-Control")

            let task = Task {
                do {
                    let (bytes, response) = try await sseSession.bytes(for: request)
                    if let http = response as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
                        throw SidecarError.http(statusCode: http.statusCode, body: "SSE 连接被拒绝")
                    }

                    var frames = ServerEventBuffer()
                    var chunk = Data()
                    func dispatch(_ payloads: [String]) throws {
                        for payload in payloads {
                            if let event = Self.decodeEvent(payload), case .dropped = continuation.yield(event) {
                                throw SidecarError.underlying("事件缓冲已满，重新同步任务状态")
                            }
                        }
                    }
                    for try await byte in bytes {
                        if Task.isCancelled { break }
                        chunk.append(byte)
                        if byte == 0x0A || chunk.count >= 4096 {
                            try dispatch(frames.append(chunk))
                            chunk.removeAll(keepingCapacity: true)
                        }
                    }
                    if !Task.isCancelled {
                        try dispatch(frames.append(chunk))
                        try dispatch(frames.finish())
                    }
                    continuation.finish()
                } catch is CancellationError {
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }

            continuation.onTermination = { _ in
                task.cancel()
                sseSession.invalidateAndCancel()
            }
        }
    }

    /// 解码单个 SSE data 负载；解码失败返回 nil（容错：坏事件不中断整条流），
    /// Log the protocol failure without copying payload or decoder details to system logs.
    private static func decodeEvent(_ payload: String) -> JobEvent? {
        guard let data = payload.data(using: .utf8) else { return nil }
        do {
            return try JSONDecoder().decode(JobEvent.self, from: data)
        } catch {
            NSLog("[SSE] 忽略无法解析的事件，请检查服务协议版本")
            return nil
        }
    }
}

/// 空 JSON 请求体（"{}"），用于契约中无 body 的 POST 端点
private struct EmptyBody: Encodable {}
