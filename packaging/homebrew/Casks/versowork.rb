cask "versowork" do
  version "0.3.1"
  sha256 "02a6fdaaae11f78229cd891fa274454b8df138ccc2e1c54c6ba59435bbcc20db"

  url "https://github.com/mlubbad/versowork/releases/download/v#{version}/VersoWork_#{version}_aarch64.dmg"
  name "VersoWork"
  desc "Open-source model-agnostic native desktop workspace for chat, artifacts, MCP, and agentic coding"
  homepage "https://github.com/mlubbad/versowork"

  depends_on macos: ">= :monterey"
  depends_on arch: :arm64

  app "VersoWork.app"

  postflight do
    system_command "/usr/bin/xattr",
                   args: ["-cr", "#{appdir}/VersoWork.app"],
                   sudo: false
  end

  zap trash: [
    "~/Library/Application Support/dev.versowork.app",
    "~/Library/Caches/dev.versowork.app",
    "~/Library/Preferences/dev.versowork.app.plist",
  ]
end
