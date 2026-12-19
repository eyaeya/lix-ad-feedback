# 第三方许可声明

`lix` 只用 Python 标准库，不依赖任何第三方库。下面是它参考过的开源项目。

## C3H3-AI/ha-lixiang

设备签名身份（key-suite）的引导协议与 App 通用材料来自 <https://github.com/C3H3-AI/ha-lixiang>
（提交 `8836be0dbd8e6d6df17a1a42c5dfbd0427402f98`）。经本项目精简移植为纯标准库实现，见 `scripts/lix/identity.py`。

> Protocol and key-suite bootstrap implementation adapted from C3H3-AI/ha-lixiang
> https://github.com/C3H3-AI/ha-lixiang/tree/8836be0dbd8e6d6df17a1a42c5dfbd0427402f98
>
> MIT License
>
> Copyright (c) 2026
>
> Permission is hereby granted, free of charge, to any person obtaining a copy
> of this software and associated documentation files (the "Software"), to deal
> in the Software without restriction, including without limitation the rights
> to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all
> copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
> IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
> FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
> AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
> LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
> OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
> SOFTWARE.

## 运行时由浏览器加载的脚本

本机登录页在登录时从官方的 CDN 加载人机验证脚本（顶象、极验、阿里云），不随本工具分发，也不包含在本仓库里。
