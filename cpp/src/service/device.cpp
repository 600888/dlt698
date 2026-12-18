#include <dlt698/codec/data_codec.hpp>
#include <dlt698/service/device.hpp>
#include <map>
#include <mutex>

namespace dlt698::service {
namespace {
/** @brief 不可变对象快照；目录在发布时整体替换提供者，读者无需持有设备锁。 */
class Snapshot final : public IObjectProvider {
   public:
    std::map<std::uint8_t, model::Data> values;
    std::map<std::uint8_t, std::size_t> sizes;
    ObjectSchema schema;
    // 旧 define 接口预留属性预算，但在首次 set 前不对外发布。
    std::vector<AttributeSchema> declared;

    ObjectValue read(const model::Oad& attribute) override {
        if (attribute.attribute & 0xe0) return std::uint8_t{3};
        const auto it = values.find(attribute.attribute);
        if (it == values.end()) return std::uint8_t{4};
        const auto& value = it->second;
        if (!attribute.index) return value;
        const std::vector<model::Data>* elements = nullptr;
        if (value.type() == model::DataType::array) elements = &value.as<model::Array>().value;
        if (value.type() == model::DataType::structure)
            elements = &value.as<model::Structure>().value;
        if (!elements || attribute.index > elements->size()) return std::uint8_t{8};
        return (*elements)[attribute.index - 1];
    }
};
}  // namespace

struct Device::Impl {
    DeviceOptions options;
    std::shared_ptr<ObjectRegistry> objects = std::make_shared<ObjectRegistry>();
    std::map<std::uint16_t, std::shared_ptr<Snapshot>> snapshots;
    std::size_t bytes = 0;
    std::size_t attributes = 0;
    std::mutex mutex;

    explicit Impl(DeviceOptions value) : options(std::move(value)) {}

    std::shared_ptr<Snapshot> prepare(std::uint16_t oi) const {
        const auto it = snapshots.find(oi);
        if (it != snapshots.end()) return std::make_shared<Snapshot>(*it->second);
        auto next = std::make_shared<Snapshot>();
        next->schema.oi = oi;
        if (const auto object = standard::find_object(oi)) next->schema.name = object->name;
        return next;
    }

    void commit(const std::shared_ptr<Snapshot>& next) {
        // 目录切换前完成所有可能分配内存的准备工作，旧快照仍可供并发 GET 使用。
        auto prepared = snapshots;
        prepared.insert_or_assign(next->schema.oi, next);
        objects->publish_object(next->schema, next);
        snapshots.swap(prepared);
    }

    Result<void> publish(model::Oad attribute, model::Data value,
                         std::optional<bool> writable = {}) {
        if (!attribute.attribute || attribute.attribute > 31 || attribute.index)
            return Error{ErrorCode::invalid_value, 0, "complete attribute OAD required"};
        const auto current = snapshots.find(attribute.oi);
        const Snapshot* old = current == snapshots.end() ? nullptr : current->second.get();
        const bool published = old && old->values.count(attribute.attribute);
        std::optional<AttributeSchema> declared;
        if (old) {
            for (const auto& a : old->declared)
                if (a.number == attribute.attribute) declared = a;
            for (const auto& a : old->schema.attributes)
                if (a.number == attribute.attribute) declared = a;
        }
        // 只有显式声明才能创建自定义点位或授予写权限；set 永远保留原权限。
        if (writable.has_value() && declared)
            return Error{ErrorCode::busy, 0, "duplicate device attribute"};
        if (standard::find_object(attribute.oi)) {
            auto valid = standard::validate_value(attribute, value, options.layout, options.limits);
            if (!valid) return valid.error();
            const auto spec = standard::find_attribute(attribute);
            if (!spec || !spec->readable || (writable.value_or(false) && !spec->writable))
                return Error{ErrorCode::unsupported_service, 0, "standard attribute permission"};
        } else if (!declared && !writable.has_value()) {
            return Error{ErrorCode::unsupported_tag, 0, "undefined custom attribute"};
        }
        if (declared && declared->type != value.type())
            return Error{ErrorCode::invalid_value, 0, "device attribute type"};
        if ((!old && snapshots.size() >= options.max_objects) ||
            (!declared && attributes >= options.max_attributes))
            return Error{ErrorCode::resource_limit, 0, "device schema budget"};
        auto encoded = codec::encode_data(value, options.limits);
        if (!encoded) return encoded.error();
        const auto old_bytes = published ? old->sizes.at(attribute.attribute) : 0;
        const auto size = encoded.value().size();
        if (size > options.max_value_bytes - (bytes - old_bytes))
            return Error{ErrorCode::resource_limit, 0, "device value bytes"};
        auto next = prepare(attribute.oi);
        if (!published)
            next->schema.attributes.push_back(
                {attribute.attribute, value.type(), true, writable.value_or(false), false});
        next->values.insert_or_assign(attribute.attribute, std::move(value));
        next->sizes.insert_or_assign(attribute.attribute, size);
        commit(next);
        bytes = bytes - old_bytes + size;
        if (!declared) ++attributes;
        return {};
    }

    Result<void> element(model::Oad attribute, model::Data value) {
        const auto object = snapshots.find(attribute.oi);
        if (object == snapshots.end())
            return Error{ErrorCode::unsupported_tag, 0, "unpublished object"};
        const auto it = object->second->values.find(attribute.attribute);
        if (it == object->second->values.end())
            return Error{ErrorCode::unsupported_tag, 0, "unpublished attribute"};
        const auto& complete = it->second;
        const std::vector<model::Data>* elements = nullptr;
        if (complete.type() == model::DataType::array)
            elements = &complete.as<model::Array>().value;
        if (complete.type() == model::DataType::structure)
            elements = &complete.as<model::Structure>().value;
        if (!elements || attribute.index > elements->size() ||
            (*elements)[attribute.index - 1].type() != value.type())
            return Error{ErrorCode::invalid_value, 0, "element index/type"};
        auto changed = *elements;
        changed[attribute.index - 1] = std::move(value);
        attribute.index = 0;
        return publish(attribute, complete.type() == model::DataType::array
                                      ? model::Data{model::Array{std::move(changed)}}
                                      : model::Data{model::Structure{std::move(changed)}});
    }
};

Device::Device(DeviceOptions options) {
    if (!standard::validate_layout(options.layout) || !options.max_objects ||
        !options.max_attributes || !options.max_value_bytes || !options.limits.max_data_bytes ||
        !options.limits.max_elements || !options.limits.max_depth)
        throw std::invalid_argument("invalid device options");
    impl_ = std::make_unique<Impl>(std::move(options));
}

Device::~Device() = default;

Result<void> Device::set(model::Oad attribute, model::Data value) {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->publish(attribute, std::move(value));
}

Result<void> Device::set_element(model::Oad attribute, model::Data value) {
    if (!attribute.index || !attribute.attribute || attribute.attribute > 31)
        return Error{ErrorCode::invalid_value, 0, "element OAD required"};
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->element(attribute, std::move(value));
}

Result<void> Device::define_attribute(model::Oad attribute, model::Data value, bool writable) {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->publish(attribute, std::move(value), writable);
}

Result<void> Device::define_method(model::Omd method, std::optional<model::DataType> parameter_type,
                                   std::optional<model::DataType> return_type) {
    if (!method.method || method.mode) return Error{ErrorCode::invalid_value, 0, "method OMD"};
    std::lock_guard<std::mutex> lock(impl_->mutex);
    if (!impl_->snapshots.count(method.oi) && impl_->snapshots.size() >= impl_->options.max_objects)
        return Error{ErrorCode::resource_limit, 0, "device objects"};
    auto next = impl_->prepare(method.oi);
    for (const auto& item : next->schema.methods)
        if (item.number == method.method)
            return Error{ErrorCode::busy, 0, "duplicate device method"};
    next->schema.methods.push_back({method.method, parameter_type, return_type, true});
    impl_->commit(next);
    return {};
}

std::optional<MethodSchema> Device::method_schema(model::Omd method) const {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    const auto object = impl_->snapshots.find(method.oi);
    if (object != impl_->snapshots.end())
        for (const auto& item : object->second->schema.methods)
            if (item.number == method.method) return item;
    return {};
}

std::uint8_t Device::write(model::Oad attribute, model::Data value) {
    if (attribute.attribute & 0xe0) return 3;
    std::lock_guard<std::mutex> lock(impl_->mutex);
    const auto object = impl_->snapshots.find(attribute.oi);
    if (object == impl_->snapshots.end()) return 4;
    // 权限、索引和类型均以最新快照为准，元素写入不能覆盖并发更新的其他元素。
    for (const auto& item : object->second->schema.attributes) {
        if (item.number != attribute.attribute) continue;
        if (!item.writable) return 3;
        if (attribute.index) {
            const auto current = object->second->read(attribute);
            if (const auto dar = std::get_if<std::uint8_t>(&current)) return *dar;
        }
        auto result = attribute.index ? impl_->element(attribute, std::move(value))
                                      : impl_->publish(attribute, std::move(value));
        if (result) return 0;
        return result.error().code == ErrorCode::resource_limit ? 255 : 7;
    }
    return 4;
}

ObjectValue Device::get(model::Oad attribute) const { return impl_->objects->read(attribute); }

Result<void> Device::define(ObjectSchema schema) {
    if (standard::find_object(schema.oi) || !schema.methods.empty() || schema.attributes.empty() ||
        schema.attributes.size() > 31)
        return Error{ErrorCode::invalid_value, 0, "custom read-only schema required"};
    bool seen[32]{};
    for (const auto& a : schema.attributes) {
        if (!a.number || a.number > 31 || seen[a.number] || !a.readable || a.writable || a.record)
            return Error{ErrorCode::invalid_value, 0, "custom attribute schema"};
        seen[a.number] = true;
    }
    std::lock_guard<std::mutex> lock(impl_->mutex);
    if (impl_->snapshots.count(schema.oi)) return Error{ErrorCode::busy, 0, "duplicate device OI"};
    if (impl_->snapshots.size() >= impl_->options.max_objects ||
        schema.attributes.size() > impl_->options.max_attributes - impl_->attributes)
        return Error{ErrorCode::resource_limit, 0, "device schema budget"};
    auto next = impl_->prepare(schema.oi);
    next->schema.name = std::move(schema.name);
    next->declared = std::move(schema.attributes);
    impl_->snapshots.emplace(schema.oi, next);
    impl_->attributes += next->declared.size();
    return {};
}

std::shared_ptr<ObjectRegistry> Device::objects() const { return impl_->objects; }
}  // namespace dlt698::service
