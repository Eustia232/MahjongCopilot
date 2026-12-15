import UIKit
import WebKit

/// MahjongCopilot iOS 主视图控制器
///
/// 界面层级：
/// 1. 底层全屏雀魂 `WKWebView`：首包前注入 `liqi_ws_hook.js` 保序回传 WebSocket 帧；
/// 2. 右侧常驻半透明可上下拖动悬浮小药丸：使用独立 `UIPanGestureRecognizer` + `UITapGestureRecognizer`，
///    确保真机轻点一触即开、拖拽顺滑不吞点击；
/// 3. 左侧半透明遮罩 + 右侧专业战情抽屉（顶部把手支持右滑收起，内嵌本地 Bundle `web/index.html` + 41 张 SVG 牌面）。
final class MainViewController: UIViewController, WKScriptMessageHandler, WKNavigationDelegate {
    private let onnxBridge = OnnxInferenceBridge()
    private lazy var mobileBridge = MobileBridge(onnxBridge: onnxBridge)

    private var gameWebView: WKWebView!
    private var scrimView: UIView!
    private var drawerContainer: UIView!
    private var drawerHandleBar: UIView!
    private var panelWebView: WKWebView!
    private var floatingPill: UIView!

    private var drawerWidthConstraint: NSLayoutConstraint?
    private var drawerTrailingConstraint: NSLayoutConstraint?
    private var pillCenterYConstraint: NSLayoutConstraint?

    private var isDrawerOpen: Bool = false
    private var pillPanStartOffset: CGFloat = 0

    override var prefersStatusBarHidden: Bool { true }
    override var prefersHomeIndicatorAutoHidden: Bool { true }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .black

        setupGameWebView()
        setupDrawerOverlay()
        setupFloatingPill()

        mobileBridge.panelWebView = panelWebView
        mobileBridge.onRequestCloseDrawer = { [weak self] in
            self?.setDrawerVisible(false, animated: true)
        }
        mobileBridge.onRequestReloadGame = { [weak self] in
            self?.gameWebView.reload()
        }

        // 后台异步加载离线 ONNX 双模型，确保主线程 0 卡顿
        mobileBridge.startModelLoading()

        loadGamePage()
        loadPanelBundlePage()
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        updateDrawerWidthForCurrentBounds()
        clampPillVerticalOffset()
    }

    deinit {
        gameWebView?.configuration.userContentController.removeScriptMessageHandler(
            forName: MobileConfig.wsMessageHandlerName
        )
        panelWebView?.configuration.userContentController.removeScriptMessageHandler(
            forName: MobileConfig.uiBridgeHandlerName
        )
    }

    // MARK: - 1. 底层全屏雀魂 WKWebView

    private func setupGameWebView() {
        let userContentController = WKUserContentController()
        userContentController.add(
            WeakScriptMessageHandler(delegate: self),
            name: MobileConfig.wsMessageHandlerName
        )

        // 首包前注入 WebSocket Hook 脚本
        if let hookUrl = Bundle.main.url(
            forResource: MobileConfig.wsHookResourceName,
            withExtension: MobileConfig.wsHookResourceExt
        ),
           let hookJs = try? String(contentsOf: hookUrl, encoding: .utf8) {
            let script = WKUserScript(
                source: hookJs,
                injectionTime: .atDocumentStart,
                forMainFrameOnly: false
            )
            userContentController.addUserScript(script)
        }

        let config = WKWebViewConfiguration()
        config.userContentController = userContentController
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []

        gameWebView = WKWebView(frame: .zero, configuration: config)
        gameWebView.navigationDelegate = self
        gameWebView.translatesAutoresizingMaskIntoConstraints = false
        gameWebView.backgroundColor = .black
        gameWebView.isOpaque = true
        gameWebView.scrollView.contentInsetAdjustmentBehavior = .never
        gameWebView.scrollView.bounces = false

        view.addSubview(gameWebView)
        NSLayoutConstraint.activate([
            gameWebView.topAnchor.constraint(equalTo: view.topAnchor),
            gameWebView.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            gameWebView.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            gameWebView.trailingAnchor.constraint(equalTo: view.trailingAnchor)
        ])
    }

    private func loadGamePage() {
        guard let url = URL(string: MobileConfig.defaultMajsoulURL) else { return }
        gameWebView.load(URLRequest(url: url))
    }

    // MARK: - 2. 左侧遮罩与右侧专业战情抽屉

    private func setupDrawerOverlay() {
        // 半透明遮罩：点击立即收起抽屉
        scrimView = UIView()
        scrimView.translatesAutoresizingMaskIntoConstraints = false
        scrimView.backgroundColor = UIColor.black.withAlphaComponent(0.45)
        scrimView.alpha = 0
        scrimView.isHidden = true
        let scrimTap = UITapGestureRecognizer(target: self, action: #selector(handleScrimTap))
        scrimView.addGestureRecognizer(scrimTap)
        view.addSubview(scrimView)
        NSLayoutConstraint.activate([
            scrimView.topAnchor.constraint(equalTo: view.topAnchor),
            scrimView.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            scrimView.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            scrimView.trailingAnchor.constraint(equalTo: view.trailingAnchor)
        ])

        // 抽屉容器
        drawerContainer = UIView()
        drawerContainer.translatesAutoresizingMaskIntoConstraints = false
        drawerContainer.backgroundColor = UIColor(red: 0.08, green: 0.09, blue: 0.12, alpha: 0.96)
        drawerContainer.layer.shadowColor = UIColor.black.cgColor
        drawerContainer.layer.shadowOpacity = 0.45
        drawerContainer.layer.shadowRadius = 14
        drawerContainer.layer.shadowOffset = CGSize(width: -4, height: 0)
        drawerContainer.isHidden = true

        let initialWidth = computeDrawerWidth(for: view.bounds.width)
        let widthConstraint = drawerContainer.widthAnchor.constraint(equalToConstant: initialWidth)
        let trailingConstraint = drawerContainer.trailingAnchor.constraint(
            equalTo: view.trailingAnchor,
            constant: initialWidth
        )
        drawerWidthConstraint = widthConstraint
        drawerTrailingConstraint = trailingConstraint

        view.addSubview(drawerContainer)
        NSLayoutConstraint.activate([
            drawerContainer.topAnchor.constraint(equalTo: view.topAnchor),
            drawerContainer.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            widthConstraint,
            trailingConstraint
        ])

        // 抽屉顶部把手栏（支持右滑收起与轻点关闭按钮）
        drawerHandleBar = UIView()
        drawerHandleBar.translatesAutoresizingMaskIntoConstraints = false
        drawerHandleBar.backgroundColor = UIColor(white: 1.0, alpha: 0.06)

        let gripIndicator = UIView()
        gripIndicator.translatesAutoresizingMaskIntoConstraints = false
        gripIndicator.backgroundColor = UIColor(white: 1.0, alpha: 0.35)
        gripIndicator.layer.cornerRadius = 2.5
        drawerHandleBar.addSubview(gripIndicator)

        let closeBtn = UIButton(type: .system)
        closeBtn.translatesAutoresizingMaskIntoConstraints = false
        closeBtn.setTitle("收起 ›", for: .normal)
        closeBtn.setTitleColor(UIColor(white: 0.92, alpha: 0.9), for: .normal)
        closeBtn.titleLabel?.font = .systemFont(ofSize: 12, weight: .medium)
        closeBtn.addTarget(self, action: #selector(handleScrimTap), for: .touchUpInside)
        drawerHandleBar.addSubview(closeBtn)

        let swipeClose = UISwipeGestureRecognizer(target: self, action: #selector(handleDrawerSwipeRight))
        swipeClose.direction = .right
        drawerHandleBar.addGestureRecognizer(swipeClose)

        drawerContainer.addSubview(drawerHandleBar)
        NSLayoutConstraint.activate([
            drawerHandleBar.topAnchor.constraint(equalTo: drawerContainer.safeAreaLayoutGuide.topAnchor),
            drawerHandleBar.leadingAnchor.constraint(equalTo: drawerContainer.leadingAnchor),
            drawerHandleBar.trailingAnchor.constraint(equalTo: drawerContainer.trailingAnchor),
            drawerHandleBar.heightAnchor.constraint(equalToConstant: MobileConfig.OverlayUI.drawerHandleBarHeight),

            gripIndicator.centerXAnchor.constraint(equalTo: drawerHandleBar.centerXAnchor),
            gripIndicator.centerYAnchor.constraint(equalTo: drawerHandleBar.centerYAnchor),
            gripIndicator.widthAnchor.constraint(equalToConstant: 42),
            gripIndicator.heightAnchor.constraint(equalToConstant: 5),

            closeBtn.centerYAnchor.constraint(equalTo: drawerHandleBar.centerYAnchor),
            closeBtn.trailingAnchor.constraint(equalTo: drawerHandleBar.trailingAnchor, constant: -12)
        ])

        // 独立专业战情前端 WKWebView
        let panelContentController = WKUserContentController()
        panelContentController.add(
            WeakScriptMessageHandler(delegate: self),
            name: MobileConfig.uiBridgeHandlerName
        )

        let panelConfig = WKWebViewConfiguration()
        panelConfig.userContentController = panelContentController

        panelWebView = WKWebView(frame: .zero, configuration: panelConfig)
        panelWebView.translatesAutoresizingMaskIntoConstraints = false
        panelWebView.isOpaque = false
        panelWebView.backgroundColor = .clear
        panelWebView.scrollView.backgroundColor = .clear
        panelWebView.navigationDelegate = self

        drawerContainer.addSubview(panelWebView)
        NSLayoutConstraint.activate([
            panelWebView.topAnchor.constraint(equalTo: drawerHandleBar.bottomAnchor),
            panelWebView.bottomAnchor.constraint(equalTo: drawerContainer.bottomAnchor),
            panelWebView.leadingAnchor.constraint(equalTo: drawerContainer.leadingAnchor),
            panelWebView.trailingAnchor.constraint(equalTo: drawerContainer.trailingAnchor)
        ])
    }

    private func loadPanelBundlePage() {
        guard let resURL = Bundle.main.resourceURL else { return }
        let webDir = resURL.appendingPathComponent(MobileConfig.webBundleFolder, isDirectory: true)
        let indexUrl = webDir.appendingPathComponent(MobileConfig.webEntryFile)
        if FileManager.default.fileExists(atPath: indexUrl.path) {
            panelWebView.loadFileURL(indexUrl, allowingReadAccessTo: webDir)
        } else {
            let fallbackHtml = """
            <!doctype html><html><body style="background:#14161d;color:#e6edf3;font-family:-apple-system;padding:24px;">
            <h3>MahjongCopilot iOS</h3><p>本地 web/index.html 尚未同步，请通过 CI 或脚本同步 gui/web。</p>
            </body></html>
            """
            panelWebView.loadHTMLString(fallbackHtml, baseURL: nil)
        }
    }

    // MARK: - 3. 右侧可上下拖动半透明悬浮小药丸

    private func setupFloatingPill() {
        floatingPill = UIView()
        floatingPill.translatesAutoresizingMaskIntoConstraints = false
        floatingPill.alpha = MobileConfig.OverlayUI.pillAlpha
        floatingPill.backgroundColor = UIColor(red: 0.12, green: 0.14, blue: 0.19, alpha: 0.88)
        floatingPill.layer.cornerRadius = MobileConfig.OverlayUI.pillCornerRadius
        floatingPill.layer.maskedCorners = [.layerMinXMinYCorner, .layerMinXMaxYCorner]
        floatingPill.layer.borderWidth = 1.0
        floatingPill.layer.borderColor = UIColor(red: 0.54, green: 0.71, blue: 0.97, alpha: 0.45).cgColor
        floatingPill.layer.shadowColor = UIColor.black.cgColor
        floatingPill.layer.shadowOpacity = 0.35
        floatingPill.layer.shadowRadius = 8
        floatingPill.layer.shadowOffset = CGSize(width: -2, height: 2)

        let titleLabel = UILabel()
        titleLabel.translatesAutoresizingMaskIntoConstraints = false
        titleLabel.text = "AI"
        titleLabel.textColor = .white
        titleLabel.font = .systemFont(ofSize: 14, weight: .semibold)
        titleLabel.textAlignment = .center
        floatingPill.addSubview(titleLabel)
        NSLayoutConstraint.activate([
            titleLabel.centerXAnchor.constraint(equalTo: floatingPill.centerXAnchor),
            titleLabel.centerYAnchor.constraint(equalTo: floatingPill.centerYAnchor)
        ])

        // 标准独立 Tap + Pan 手势，避免点击被拖动吞掉，保证真机一触即开
        let tapGesture = UITapGestureRecognizer(target: self, action: #selector(handlePillTap))
        let panGesture = UIPanGestureRecognizer(target: self, action: #selector(handlePillPan(_:)))
        floatingPill.addGestureRecognizer(tapGesture)
        floatingPill.addGestureRecognizer(panGesture)

        view.addSubview(floatingPill)
        let centerY = floatingPill.centerYAnchor.constraint(equalTo: view.centerYAnchor, constant: 0)
        pillCenterYConstraint = centerY

        NSLayoutConstraint.activate([
            floatingPill.trailingAnchor.constraint(
                equalTo: view.trailingAnchor,
                constant: -MobileConfig.OverlayUI.pillEdgeMargin
            ),
            floatingPill.widthAnchor.constraint(equalToConstant: MobileConfig.OverlayUI.pillWidth),
            floatingPill.heightAnchor.constraint(equalToConstant: MobileConfig.OverlayUI.pillHeight),
            centerY
        ])
    }

    // MARK: - 交互响应与动画

    @objc private func handlePillTap() {
        setDrawerVisible(!isDrawerOpen, animated: true)
    }

    @objc private func handlePillPan(_ gesture: UIPanGestureRecognizer) {
        guard let constraint = pillCenterYConstraint else { return }
        switch gesture.state {
        case .began:
            pillPanStartOffset = constraint.constant
        case .changed:
            let translation = gesture.translation(in: view)
            constraint.constant = clampedPillOffset(pillPanStartOffset + translation.y)
        default:
            break
        }
    }

    @objc private func handleScrimTap() {
        setDrawerVisible(false, animated: true)
    }

    @objc private func handleDrawerSwipeRight() {
        setDrawerVisible(false, animated: true)
    }

    private func setDrawerVisible(_ visible: Bool, animated: Bool) {
        isDrawerOpen = visible
        let width = drawerWidthConstraint?.constant ?? computeDrawerWidth(for: view.bounds.width)

        if visible {
            scrimView.isHidden = false
            drawerContainer.isHidden = false
            mobileBridge.pushCurrentStateToPanel()
        }

        drawerTrailingConstraint?.constant = visible ? 0 : width

        let animations = {
            self.view.layoutIfNeeded()
            self.scrimView.alpha = visible ? 1.0 : 0.0
            self.floatingPill.alpha = visible ? 0.0 : MobileConfig.OverlayUI.pillAlpha
        }

        let completion: (Bool) -> Void = { _ in
            if !visible {
                self.scrimView.isHidden = true
                self.drawerContainer.isHidden = true
            }
            self.floatingPill.isHidden = visible
        }

        if !visible {
            floatingPill.isHidden = false
        }

        if animated {
            UIView.animate(
                withDuration: MobileConfig.OverlayUI.animationDuration,
                delay: 0,
                usingSpringWithDamping: MobileConfig.OverlayUI.animationSpringDamping,
                initialSpringVelocity: 0.4,
                options: [.curveEaseInOut, .allowUserInteraction],
                animations: animations,
                completion: completion
            )
        } else {
            animations()
            completion(true)
        }
    }

    private func computeDrawerWidth(for containerWidth: CGFloat) -> CGFloat {
        guard containerWidth > 0 else { return MobileConfig.OverlayUI.drawerMinWidth }
        let desired = max(containerWidth * MobileConfig.OverlayUI.drawerWidthRatio, MobileConfig.OverlayUI.drawerMinWidth)
        return min(desired, containerWidth * MobileConfig.OverlayUI.drawerMaxWidthRatio)
    }

    private func updateDrawerWidthForCurrentBounds() {
        let newWidth = computeDrawerWidth(for: view.bounds.width)
        drawerWidthConstraint?.constant = newWidth
        if !isDrawerOpen {
            drawerTrailingConstraint?.constant = newWidth
        }
    }

    private func clampedPillOffset(_ proposed: CGFloat) -> CGFloat {
        let halfH = view.bounds.height * 0.5
        let safeTop = view.safeAreaInsets.top + MobileConfig.OverlayUI.pillVerticalSafeInset + MobileConfig.OverlayUI.pillHeight * 0.5
        let safeBottom = view.safeAreaInsets.bottom + MobileConfig.OverlayUI.pillVerticalSafeInset + MobileConfig.OverlayUI.pillHeight * 0.5
        let minOffset = -max(halfH - safeTop, 0)
        let maxOffset = max(halfH - safeBottom, 0)
        return min(max(proposed, minOffset), maxOffset)
    }

    private func clampPillVerticalOffset() {
        guard let constraint = pillCenterYConstraint else { return }
        constraint.constant = clampedPillOffset(constraint.constant)
    }

    // MARK: - WKScriptMessageHandler & WKNavigationDelegate

    func userContentController(
        _ userContentController: WKUserContentController,
        didReceive message: WKScriptMessage
    ) {
        if message.name == MobileConfig.wsMessageHandlerName {
            guard let dict = message.body as? [String: Any], let socket = dict["socket"] as? String else { return }
            if dict["direction"] as? String == "close" {
                mobileBridge.socketClosed(socket)
            } else if let b64 = dict["b64"] as? String, !b64.isEmpty {
                mobileBridge.handleWsFrame(base64Payload: b64, socket: socket)
            }
        } else if message.name == MobileConfig.uiBridgeHandlerName {
            mobileBridge.handleUiBridgeMessage(message.body)
        }
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        if webView === gameWebView { mobileBridge.resetConnection() }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if webView === panelWebView {
            mobileBridge.pushCurrentStateToPanel()
        }
    }
}
