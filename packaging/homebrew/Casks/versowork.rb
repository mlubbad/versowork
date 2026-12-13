cask "versowork" do
  version "0.2.1"
  sha256 "433734352deffa72d1a26c77091a57e1cf33b6cf08e2e4078324cb9b9a00a4be"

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
