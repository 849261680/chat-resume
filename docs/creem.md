# Chat Resume 的 Creem 月付接入

Creem 与 PayPal 使用同一份 Plus 权益。只向支付方传递商品、随机订单标识和回跳地址，不发送简历或求职资料。用户在 Creem 托管页面输入付款资料。退款仍由站内客服受理，运营者核实后在原收款渠道操作。

## 测试环境

1. 在 [Creem 后台](https://www.creem.io/dashboard) 开启 [Test Mode](https://docs.creem.io/getting-started/test-mode)。创建有效的 USD 月付商品，建议与 PayPal 的 Plus 价格一致，当前按每月 10 美元测试。不要配置试用期。
2. 使用独立的本地测试数据库。设置后端的 `APP_ENV=test`，并将 `FRONTEND_URL` 指向对应测试前端。不要把正式服务改成测试环境。
3. 通过后端密钥配置提供 `CREEM_MODE=test`、测试用 `CREEM_API_KEY`、`CREEM_PRODUCT_ID` 和该通知端点的 `CREEM_WEBHOOK_SECRET`。正式部署拒绝测试模式。不要把密钥放进前端、工单或提交记录。
4. 在测试商店添加 HTTPS Webhook，指向测试后端的 `/api/billing/creem/webhook`。本地转发仅暴露此路径，保留原始请求体与 `creem-signature` 头。订阅以下事件。

   - `checkout.completed`、`subscription.paid`、`subscription.active`、`subscription.update`
   - `subscription.scheduled_cancel`、`subscription.canceled`、`subscription.expired`
   - `subscription.past_due`、`subscription.unpaid`、`subscription.paused`、`subscription.trialing`
   - `refund.created`、`dispute.created`

5. 重启后端。匿名访问 `GET /api/billing/creem/plan` 应返回月付美元报价。没有启用时返回 `{"enabled":false}`。同价时可选两个渠道，异价时展示 Creem，Creem 报价失败时回退 PayPal。

## 验收

- 在英文定价页选择 Plus。确认价格后进入银行卡结账，使用官方测试卡。单独访问 `/en/settings?billing=creem` 不能开通会员。
- [Creem 官方 SDK 2.7.0 的 Checkout 接口](https://unpkg.com/creem@2.7.0/src/sdk/checkouts.ts)仅提供创建和查询。「暂不升级」仅关闭本站弹窗，不能撤销托管链接。不要用取消订阅接口关闭未付款订单。
- 在中英文定价页或设置页点击「暂不升级」，刷新后继续原订单。服务端通过 `GET /v1/checkouts?checkout_id=…` 重新核对原订单，只有仍可付款时才跳转。旧订单缺少本地链接时需由 Creem 返回 `checkout_url`。两处都没有链接时，提示用户核对状态或联系客服。
- 验证处理中、已支付或查询失败时不返回付款链接。Creem 返回 `expired` 并同步后才可切换渠道。未解决的订单会拦截跨渠道重复订阅和账户删除。
- 支付后检查设置页的 Plus 与 200 条月消息额度。另一个账户不得同步或取消该订单。后台重复发送同一通知不得重复开通。
- 首期全额折扣验收：在测试商店创建仅限 Plus、只生效一次的 100% 折扣码。确认首期应付 0、结账完成后同步两次均为 Plus，取消后恢复免费。折扣金额以服务端查询的结账订单为准，订阅的最新交易可能显示折扣为 0。优惠仅适用于匹配的首笔交易，后续续费需独立核验。
- 验证续费后对上期退款不影响本期，部分退款保留权益，本期全额退款关闭权益。退款并不自动取消后续续费。
- 网站内取消订阅立即终止权益。Creem 外部安排的到期取消保留已付期内的权益。超过已支付时段，即使漏收续费通知，也不得继续授权。
- 在 Creem 后台检查投递记录。失败时先核对模式和签名密钥，修复后重发通知。设置页也会读取服务端真实状态。

## 上线前

完成商户审核、核实结算账户和客服邮箱，确认正式商品、税费及退款说明。正式商店单独配置商品、API 密钥和 Webhook 密钥，回调地址按现有生产 API 域名为
`https://chat-resume-production-d148.up.railway.app/api/billing/creem/webhook`。
仅在正式收款获准且部署完成后开启 `CREEM_MODE=live`。已有订阅时须保留对应渠道的同步、取消和退款处理能力，不能简单删除密钥。

参考 [托管结账](https://docs.creem.io/api-reference/endpoint/create-checkout)、[订阅查询](https://docs.creem.io/api-reference/endpoint/get-subscription)、[事件及签名](https://docs.creem.io/code/webhooks)、[取消订阅](https://docs.creem.io/api-reference/endpoint/cancel-subscription)。
