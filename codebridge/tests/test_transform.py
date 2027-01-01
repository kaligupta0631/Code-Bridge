from codebridge.transform.rule_based import to_controller_from_jaxrs, to_controller_from_servlet_or_action

SERVLET_WITH_JDBC = """package com.acme.web;

import java.io.IOException;
import java.io.PrintWriter;
import java.sql.Connection;
import java.sql.SQLException;
import javax.servlet.ServletException;
import javax.servlet.http.HttpServlet;
import javax.servlet.http.HttpServletRequest;
import javax.servlet.http.HttpServletResponse;
import com.acme.dao.ItemDao;
import com.acme.util.DbUtil;

public class ItemServlet extends HttpServlet {

    private ItemDao dao = new ItemDao();

    protected void doGet(HttpServletRequest request, HttpServletResponse response) throws ServletException, IOException {
        String id = request.getParameter("id");
        response.setContentType("text/plain");
        PrintWriter out = response.getWriter();
        out.print(count(id));
    }

    private String count(String id) {
        Connection conn = null;
        try {
            conn = DbUtil.getConnection();
            return conn.getCatalog() + id;
        } catch (SQLException e) {
            throw new RuntimeException(e);
        } finally {
            DbUtil.close(conn);
        }
    }
}
"""

JAXRS_PUT_DELETE = """package com.acme.web;

import javax.ws.rs.DELETE;
import javax.ws.rs.PUT;
import javax.ws.rs.Path;
import javax.ws.rs.PathParam;
import javax.ws.rs.Produces;
import javax.ws.rs.QueryParam;

@Path("/item")
public class ItemResource {

    @PUT
    @Path("/{id}")
    @Produces("text/plain")
    public String update(@PathParam("id") String id, @QueryParam("name") String name) {
        return id + name;
    }

    @DELETE
    @Path("/{id}")
    @Produces("text/plain")
    public String delete(@PathParam("id") String id) {
        return id;
    }
}
"""


def test_t12_injects_datasource_into_controller():
    log = []
    name, text = to_controller_from_servlet_or_action(SERVLET_WITH_JDBC, "com.acme.web", "ItemServlet", "item",
                                                       "servlet", {"ItemServlet", "ItemDao", "DbUtil"}, log)
    assert name == "ItemController"
    assert "DbUtil.getConnection()" not in text and "dataSource.getConnection()" in text
    assert "import javax.sql.DataSource;" in text
    assert "private final DataSource dataSource;" in text
    assert "public ItemController(ItemDao dao, DataSource dataSource) {" in text
    assert "return count(id);" in text                                   # T6 on the handler
    assert any("T12" in line for line in log)


def test_t12_leaves_controllers_without_jdbc_alone():
    log = []
    src = SERVLET_WITH_JDBC.replace("DbUtil.getConnection()", "null")
    _, text = to_controller_from_servlet_or_action(src, "com.acme.web", "ItemServlet", "item", "servlet",
                                                   {"ItemServlet", "ItemDao"}, log)
    assert "DataSource" not in text and not any("T12" in line for line in log)


def test_t4_maps_put_and_delete():
    log = []
    _, text = to_controller_from_jaxrs(JAXRS_PUT_DELETE, "com.acme.web", "ItemResource", {"ItemResource"}, log)
    assert '@PutMapping(value = "/{id}", produces = "text/plain")' in text
    assert '@DeleteMapping(value = "/{id}", produces = "text/plain")' in text
    assert "import org.springframework.web.bind.annotation.PutMapping;" in text
    assert "import org.springframework.web.bind.annotation.DeleteMapping;" in text
    assert "javax.ws.rs" not in text


DAO_WITH_CONCAT = """package com.acme.dao;

import java.sql.Connection;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;

public class ItemDao {

    public String findById(String id) {
        Connection conn = null;
        try {
            conn = dataSource.getConnection();
            Statement st = conn.createStatement();
            ResultSet rs = st.executeQuery("SELECT * FROM ITEMS WHERE ITEM_ID = '" + id + "' AND KIND = '" + kind() + "'");
            return rs.next() ? rs.getString(1) : null;
        } catch (SQLException e) {
            throw new RuntimeException(e);
        }
    }

    public int count(int limit) throws SQLException {
        Statement st = dataSource.getConnection().createStatement();
        ResultSet rs = st.executeQuery("SELECT COUNT(*) FROM ITEMS WHERE QTY < " + limit);
        return rs.next() ? rs.getInt(1) : 0;
    }

    public void twice(String a) throws SQLException {
        Statement st = dataSource.getConnection().createStatement();
        st.executeUpdate("DELETE FROM ITEMS WHERE ITEM_ID = '" + a + "'");
        st.close();
    }

    private String kind() {
        return "BOX";
    }
}
"""


def test_t25_binds_quoted_values_and_leaves_the_rest():
    from codebridge.transform.rule_based import bind_sql_parameters
    log = []
    out = bind_sql_parameters(DAO_WITH_CONCAT, "ItemDao", log)
    assert ('PreparedStatement st = conn.prepareStatement("SELECT * FROM ITEMS WHERE ITEM_ID = ? AND KIND = ?");\n'
            "            st.setString(1, id);\n            st.setString(2, kind());\n"
            "            ResultSet rs = st.executeQuery();") in out
    assert 'QTY < " + limit' in out                    # unquoted value: maybe a number, left alone
    assert "WHERE ITEM_ID = '\" + a + \"'\"" in out     # statement used again (st.close()): left alone
    assert "import java.sql.PreparedStatement;" in out
    assert "import java.sql.Statement;" in out          # still used by the methods left alone
    assert log == ["ItemDao: T25 1 string-built SQL query -> PreparedStatement with bound parameters"]
    assert bind_sql_parameters(out, "ItemDao", []) == out


def test_t25_on_a_generated_project_and_off_for_the_model_pairs(tmp_path):
    import re
    from codebridge.analysis.run import analyze
    from codebridge.generator.generate import generate
    from codebridge.transform.rule_based import transform_project
    proj, gt = generate(41, tmp_path / "legacy", "logistics", "small", "hard")
    an = analyze(proj, with_baselines=False)
    concat = re.compile(r"execute\w*\(\"[^\"]*'\" \+")
    legacy = sum(len(concat.findall(f.read_text())) for f in proj.rglob("*.java"))
    on = transform_project(proj, tmp_path / "on", an, gt["meta"])
    off = transform_project(proj, tmp_path / "off", an, gt["meta"], post_rules=False)
    assert legacy > 0
    assert sum(len(concat.findall(f.read_text())) for f in (tmp_path / "on").rglob("*.java")) == 0
    assert sum(len(concat.findall(f.read_text())) for f in (tmp_path / "off").rglob("*.java")) == legacy
    assert sum(int(re.search(r"T25 (\d+)", l)[1]) for l in on["log"] if "T25" in l) == legacy
    assert not any("T25" in l for l in off["log"])


SERVICE_WITH_STATE = """package com.acme.service;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.springframework.stereotype.Service;

@Service
public class ItemService {

    private static final int LIMIT = 3;
    public static Map CACHE = new HashMap();
    static List<String> LAST_IDS = new ArrayList<String>();
    private static int calls = 0;

    public String use(String id) {
        calls++;
        CACHE.put(id, null);
        ItemService.LAST_IDS.add(id);
        return "CACHE" + other.CACHE + CACHE.size();
    }
}
"""


def test_t26_moves_static_collections_to_an_injected_bean():
    from codebridge.transform.shared_state import inject_shared_state
    log = []
    out, state = inject_shared_state(SERVICE_WITH_STATE, "ItemService", log)
    assert "static Map" not in out and "static List" not in out and "private static int calls = 0;" in out
    assert "sharedState.cache().put(id, null);" in out and "sharedState.lastIds().add(id);" in out
    assert 'return "CACHE" + other.CACHE + sharedState.cache().size();' in out     # text and other classes: untouched
    assert "public ItemService() {\n        this(new ItemServiceState());" in out  # tests call new ItemService()
    assert "@Autowired\n    public ItemService(ItemServiceState sharedState) {" in out
    assert "import java.util" not in out
    assert "private final Map<Object, Object> cache = Collections.synchronizedMap(new HashMap<>());" in state
    assert "private final List<String> lastIds = Collections.synchronizedList(new ArrayList<>());" in state
    assert "@Component\npublic class ItemServiceState {" in state
    assert log == ["ItemService: static field calls left for the reviewer (not a plain collection)",
                   "ItemService: T26 static CACHE, LAST_IDS -> injected thread-safe ItemServiceState"]
    assert inject_shared_state(out, "ItemService", []) == (out, None)


def test_t26_leaves_what_it_cannot_move_safely():
    from codebridge.transform.shared_state import inject_shared_state
    log = []
    out, state = inject_shared_state(SERVICE_WITH_STATE, "ItemService", log, lambda cls, field: field == "CACHE")
    assert "public static Map CACHE = new HashMap();" in out and "sharedState.lastIds()" in out
    assert "ItemService: static field CACHE left for the reviewer (other classes use it)" in log
    built = SERVICE_WITH_STATE.replace("    public String use", "    public ItemService(int x) {\n    }\n\n    public String use")
    assert inject_shared_state(built, "ItemService", []) == (built, None)
    shadowed = SERVICE_WITH_STATE.replace("use(String id)", "use(String id, Map CACHE, List LAST_IDS)")
    assert inject_shared_state(shadowed, "ItemService", []) == (shadowed, None)
    helper = SERVICE_WITH_STATE.replace("@Service\n", "")
    assert inject_shared_state(helper, "ItemService", []) == (helper, None)       # not a Spring bean


def test_t26_on_a_generated_project_and_off_for_the_model_pairs(tmp_path):
    from codebridge.analysis.run import analyze
    from codebridge.generator.generate import generate
    from codebridge.transform.rule_based import transform_project
    proj, gt = generate(41, tmp_path / "legacy", "logistics", "small", "hard")
    an = analyze(proj, with_baselines=False)
    assert any(s["type"] == "static_mutable" for s in an["smells"])
    on = transform_project(proj, tmp_path / "on", an, gt["meta"])
    off = transform_project(proj, tmp_path / "off", an, gt["meta"], post_rules=False)
    moved = [l.split(":")[0] for l in on["log"] if "T26" in l]
    assert len(moved) == 1 and not any("T26" in l for l in off["log"])
    state = f"{moved[0]}State.java"
    assert [d["modern"].endswith(state) for d in on["diffs"]].count(True) == 1
    assert [f.name for f in (tmp_path / "on").rglob("*State.java")] == [state]
    assert not list((tmp_path / "off").rglob("*State.java"))
    assert not [s for s in analyze(tmp_path / "on", with_baselines=False)["smells"] if s["type"] == "static_mutable"]
