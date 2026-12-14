import UIKit

/// MahjongCopilot iOS 应用入口
///
/// 启动时开启 `isIdleTimerDisabled = true` 防止长局对弈期间自动息屏。
@main
final class AppDelegate: UIResponder, UIApplicationDelegate {
    var window: UIWindow?

    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?
    ) -> Bool {
        application.isIdleTimerDisabled = true

        let mainWindow = UIWindow(frame: UIScreen.main.bounds)
        mainWindow.rootViewController = MainViewController()
        mainWindow.makeKeyAndVisible()
        self.window = mainWindow
        return true
    }
}
