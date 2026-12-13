cask "versowork" do
  version "0.2.2"
  sha256 "6db922eee0f2871c235919ee1fe530f279a69a5cf156f72e31d8eda12a4771eb"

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
