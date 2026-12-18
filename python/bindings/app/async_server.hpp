/** @file async_server.hpp
 * @brief C++ 托管服务端启停的异步完成桥；Python 只轮询通知，不创建线程。
 */
#pragma once
#include <atomic>
#include <dlt698/app/server.hpp>
#include <functional>
#include <map>
#include <mutex>
#include <optional>
#include <thread>
#include <tuple>

namespace dlt698::python {
/** @brief 有界的托管设备事件队列，原生线程只传递拥有型数据，不接触 Python。 */
class MutationQueue : public std::enable_shared_from_this<MutationQueue> {
   public:
    using Item = std::tuple<std::uint64_t, std::variant<model::Oad, model::Omd>, model::Data>;

    /** @brief 配置订阅，未订阅的写入不复制，未订阅的方法由服务层拒绝。
     * @param[in] writes 是否订阅远端写入。
     * @param[in] actions 是否处理远端方法。
     */
    MutationQueue(bool writes, bool actions) : writes_(writes), actions_(actions) {}

    /** @brief 为一个服务器创建只弱引用队列的原生回调。
     * @return 可在会话线程非阻塞调用的处理器。
     */
    service::MutationHandlers handlers();
    /** @brief 在所属事件循环取出全部新通知，执行前还须检查方法是否已取消。
     * @return 按到达顺序排列的标识、描述符和值，零标识表示写入通知。
     */
    std::vector<Item> drain();
    /** @brief 查询方法是否仍等待完成。
     * @param[in] token 原生方法标识。
     * @return 仅未取消且未完成的方法返回真。
     */
    bool active(std::uint64_t token) const;
    /** @brief 提交结果，已取消或重复完成的结果被丢弃。
     * @param[in] token 原生方法标识。
     * @param[in] result 拥有型 DAR 及可选数据。
     */
    void complete(std::uint64_t token, service::ActionValue result);
    /** @brief 查询队列过载次数。
     * @return 丢弃的写通知及被拒绝的方法总数。
     */
    std::size_t dropped() const;

   private:
    using Completion = std::function<void(service::ActionValue)>;
    /** @brief 限制为 256 项待分发事件、1 MiB 编码值及 256 个在途方法。
     * @param[in] descriptor 写入或方法描述符。
     * @param[in] value 已提交的值或方法参数。
     * @param[in] done 非空表示需要应答的方法。
     * @return 成功入队的方法标识，写入或超限均返回零。
     */
    std::uint64_t push(std::variant<model::Oad, model::Omd> descriptor, model::Data value,
                       Completion done);
    bool writes_, actions_;
    mutable std::mutex mutex_;
    std::vector<Item> queue_;
    std::map<std::uint64_t, Completion> pending_;
    std::uint64_t next_ = 1;
    std::size_t bytes_ = 0, dropped_ = 0;
};

struct ServerOperation {
    std::uint64_t token = 0;
    std::optional<Error> error;
};

/** @brief 复用 app::Server 的原生运行线程，额外由 C++ 管理启停等待线程。
 * @note 提交和 poll 必须从构造线程调用；同一时刻只接受一个操作。
 * 线程不持有 Python 对象或调用 Python；析构等待尚未完成的操作并停止服务器。
 * 提交函数跨线程或上次操作尚未取出时抛 std::runtime_error，创建线程失败抛
 * std::system_error；原生业务错误通过 ServerOperation.error 返回，不自动重试。
 */
class ServerRunner {
   public:
    /** @brief 共享拥有已构造的原生服务器，不立即创建线程。
     * @param[in] server 非空服务器；由桥及 Python 句柄共同持有。
     * @throws std::invalid_argument 服务器为空。
     */
    explicit ServerRunner(std::shared_ptr<app::Server> server);
    /** @brief 等待管理操作退出并停止原生运行；不得在持有 GIL 时销毁。 */
    ~ServerRunner();
    /** @brief 异步提交 TCP 监听启动。
     * @param[in] address 数字监听地址。
     * @param[in] port 监听端口，零自动分配。
     * @param[in] profile 关联场景。
     * @return 操作标识；结果由 poll 取出。
     */
    std::uint64_t start_tcp(std::string address, std::uint16_t port,
                            app::ConnectionProfile profile);
    /** @brief 异步提交默认 8E1 串口启动。
     * @param[in] path 串口路径。
     * @param[in] baud 波特率。
     * @param[in] profile 关联场景。
     * @return 操作标识；结果由 poll 取出。
     */
    std::uint64_t start_serial(std::string path, unsigned baud, app::ConnectionProfile profile);
    /** @brief 异步提交完整串口配置启动。
     * @param[in] path 串口路径。
     * @param[in] serial 字格式、流控与通道预算。
     * @param[in] link 串行帧间隔配置。
     * @param[in] profile 关联场景。
     * @return 操作标识；结果由 poll 取出。
     */
    std::uint64_t start_serial_configured(std::string path, transport::SerialOptions serial,
                                          transport::SerialLinkOptions link,
                                          app::ConnectionProfile profile);
    /** @brief 异步等待原生服务器停止，保留设备数据。
     * @return 操作标识；结果由 poll 取出。
     */
    std::uint64_t stop();
    /** @brief 非阻塞查询已经完成的操作并回收已退出的 C++ 管理线程。
     * @return 至多一条完成结果；待完成时返回空。
     * @throws std::runtime_error 非构造线程调用。
     */
    std::optional<ServerOperation> poll();

   private:
    /** @brief 检查提交与轮询的线程归属。 */
    void check() const;
    /** @brief 用 C++ 线程执行原生操作并保存拥有型结果。
     * @param[in] operation 不访问 Python 的原生操作。
     * @return 单调递增操作标识。
     * @throws std::runtime_error 上次完成未取出或操作尚未退出。
     */
    std::uint64_t submit(std::function<Result<void>()> operation);

    std::shared_ptr<app::Server> server_;
    std::thread::id owner_ = std::this_thread::get_id();
    std::thread worker_;
    std::atomic<bool> finished_{false};
    std::optional<ServerOperation> completion_;
    std::uint64_t next_token_ = 1;
};
}  // namespace dlt698::python
