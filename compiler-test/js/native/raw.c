// One JS function owns one Rust handle. Node calls it synchronously on its isolate.
#include <node_api.h>
#include <stdlib.h>
#include <string.h>

typedef struct Handle Handle;
extern Handle *asql_v1_open(const char *);
extern char *asql_v1_compile(Handle *, const char *);
extern void asql_v1_free(char *);
extern void asql_v1_close(Handle *);

static char *argument(napi_env env, napi_callback_info info, void **context) {
    napi_value value;
    size_t count = 1, bytes;
    if (napi_get_cb_info(env, info, &count, &value, NULL, context) != napi_ok ||
        count != 1 || napi_get_value_string_utf8(env, value, NULL, 0, &bytes) != napi_ok) {
        napi_throw_type_error(env, NULL, "Expected a serialized string");
        return NULL;
    }
    char *text = malloc(bytes + 1);
    if (!text || napi_get_value_string_utf8(env, value, text, bytes + 1, NULL) != napi_ok ||
        memchr(text, 0, bytes)) {
        free(text);
        napi_throw_error(env, NULL, "Invalid native input");
        return NULL;
    }
    return text;
}

static napi_value compile(napi_env env, napi_callback_info info) {
    void *handle = NULL;
    char *request = argument(env, info, &handle);
    if (!request) return NULL;
    char *output = asql_v1_compile(handle, request);
    free(request);
    napi_value response;
    napi_status status = napi_create_string_utf8(env, output, NAPI_AUTO_LENGTH, &response);
    asql_v1_free(output);
    if (status != napi_ok) {
        napi_throw_error(env, NULL, "Cannot decode Rust response");
        return NULL;
    }
    return response;
}

static void release(napi_env env, void *data, void *hint) {
    (void)env;
    (void)hint;
    asql_v1_close(data);
}

static napi_value create(napi_env env, napi_callback_info info) {
    char *source = argument(env, info, NULL);
    if (!source) return NULL;
    Handle *handle = asql_v1_open(source);
    free(source);
    napi_value function;
    if (napi_create_function(env, "compile", NAPI_AUTO_LENGTH, compile, handle, &function) != napi_ok ||
        napi_add_finalizer(env, function, handle, release, NULL, NULL) != napi_ok) {
        asql_v1_close(handle);
        napi_throw_error(env, NULL, "Cannot allocate Rust compiler");
        return NULL;
    }
    return function;
}

NAPI_MODULE_INIT() {
    (void)exports;
    napi_value factory;
    if (napi_create_function(env, "create", NAPI_AUTO_LENGTH, create, NULL, &factory) != napi_ok) {
        napi_throw_error(env, NULL, "Cannot load Rust binding");
        return NULL;
    }
    return factory;
}
